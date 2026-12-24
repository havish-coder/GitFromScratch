"""M5 HTTP API: fetch and push, limits, stalls and clients that leave (m5.md, sections 4, 5).

Real Git reads both the server's repo and the one that was fetched into.
"""

import hashlib
import http.client
import io
import json
import socket
import struct
import threading
import time
import zlib

import pytest

from tgit import transfer
from tgit.repo import init

pytest_plugins = ["forge_fixtures"]

MIB = 1024 * 1024
ABSENT = "1" * 40
NO_OBJECTS = b"TGITOBJ1\n" + bytes(24)
FILES = {"a.txt": b"one\n", "d/e/f.bin": bytes(range(256)) * 9, "empty": b""}


def post(shop, what, **kwargs):
    kwargs.setdefault("token", shop.ada)
    return shop.server.request("POST", f"{shop.path}/{what}", **kwargs)


def line(**fields):
    push = {"branch": "main", "old": None, "new": ABSENT, "force": False}
    return json.dumps({**push, **fields}).encode() + b"\n"


@pytest.fixture
def pushed(shop):
    """A shop whose main holds `one`, with its child `two` still only local."""
    shop.one = shop.commit(FILES)
    shop.two = shop.commit({**FILES, "a.txt": b"two\n"}, shop.one)
    assert shop.push(shop.one).status == 200
    return shop


# --- round trip -------------------------------------------------------------------


def test_push_then_fetch_into_an_empty_repo(pushed, git, scratch, tmp_path):
    empty = pushed.commit({})  # an empty tree
    assert pushed.push(pushed.two, pushed.one).status == 200
    assert pushed.push(empty, branch="none/yet").status == 200
    reply = pushed.server.request("GET", pushed.path + "/refs", token=pushed.ada)
    tips = {"main": pushed.two, "none/yet": empty}
    assert reply.json == {"head": "main", "branches": tips}

    reply = post(pushed, "fetch", json={"want": [pushed.two, empty], "have": [ABSENT]})
    assert reply.status == 200
    copy = init(tmp_path / "copy")
    limits = transfer.Limits(None, None, None, None)
    transfer.receive(copy, io.BytesIO(reply.body), [pushed.two, empty], [], limits)

    def objects_of(repo):
        told = git("--git-dir", str(repo), "rev-list", "--objects", *tips.values(), cwd=scratch)
        return {row.split()[0] for row in told.splitlines()}

    for repo in (pushed.folder, copy):
        git("--git-dir", str(repo), "fsck", "--strict", cwd=scratch)
        assert objects_of(repo) == objects_of(pushed.local)


def test_fetch_leaves_out_what_the_client_has(pushed):
    assert pushed.push(pushed.two, pushed.one).status == 200
    reply = post(pushed, "fetch", json={"want": [pushed.two], "have": [pushed.one]})
    oids = transfer.missing(pushed.local, [pushed.two], [pushed.one])
    assert reply.body == b"".join(transfer.pack(pushed.local, oids))


@pytest.mark.parametrize(
    "body, status",
    [
        ({"want": [ABSENT], "have": []}, 409),
        ({"want": ["main"], "have": []}, 422),
        ({"want": "1" * 40, "have": []}, 422),
        ({"want": [1], "have": []}, 422),
        ({"have": []}, 422),
        ([], 422),
    ],
)
def test_fetch_refusals(pushed, body, status):
    reply = post(pushed, "fetch", json=body)
    assert reply.status == status
    assert reply.json.get("reason") == ("fetch first" if status == 409 else None)


def test_push_log_follows_new_forward_force_and_delete(pushed, pushes):
    side = pushed.commit({"s": b"s\n"}, message="side")
    steps = [
        (pushed.two, pushed.one, "main", False),
        (side, pushed.two, "main", True),
        (pushed.one, None, "dev", False),
        (None, pushed.one, "dev", False),
    ]
    expected = [("ada", "main", None, pushed.one, False)]
    for new, old, branch, force in steps:
        reply = pushed.push(new, old, branch, force)
        assert (reply.status, reply.json) == (200, {"branch": branch, "old": old, "new": new})
        expected.append(("ada", branch, old, new, force))
        assert pushes() == expected
    assert pushed.branches() == {"main": side}


def test_a_push_that_changes_nothing_is_not_logged(pushed, pushes):
    body = line(old=pushed.one, new=pushed.one) + NO_OBJECTS
    assert post(pushed, "push", body=body).status == 200
    assert len(pushes()) == 1


@pytest.mark.parametrize(
    "new, old, branch, force, reason",
    [
        ("two", "side", "main", False, "fetch first"),  # old is stale
        ("two", "side", "main", True, "fetch first"),  # force doesn't help
        ("two", None, "main", False, "fetch first"),  # it exists already
        (None, "one", "gone", False, "fetch first"),  # deleted already
        ("side", "one", "main", False, "non-fast-forward"),
        (None, "one", "main", False, "current branch"),
        (None, "one", "main", True, "current branch"),
    ],
)
def test_rejected_push_is_409_and_changes_nothing(pushed, pushes, new, old, branch, force, reason):
    names = {"one": pushed.one, "two": pushed.two, None: None}
    names["side"] = pushed.commit({"s": b"s\n"}, message="side")
    before = pushes()
    reply = pushed.push(names[new], names[old], branch, force)
    assert (reply.status, reply.json["reason"]) == (409, reason)
    assert reply.json["error"]
    assert pushed.branches() == {"main": pushed.one} and pushes() == before


DAMAGE = {
    "nothing": lambda s: b"",
    "magic": lambda s: b"X" + s[1:],
    "cut short": lambda s: s[:-30],
    "no end": lambda s: s[:-24],
    "extra byte": lambda s: s + b"x",
    "wrong hash": lambda s: s[:9] + bytes([s[9] ^ 1]) + s[10:],
    "wrong count": lambda s: s[:-1] + b"\x63",
    "gap": lambda s: NO_OBJECTS,
}


def refused(shop, pushes, body, status=422):
    before = pushes()
    reply = post(shop, "push", body=body)
    assert reply.status == status, reply.body
    assert set(reply.json) == {"error"}
    assert shop.branches() == {"main": shop.one} and pushes() == before


@pytest.mark.parametrize("damage", DAMAGE)
def test_a_damaged_stream_is_422(pushed, pushes, damage):
    head, _, stream = pushed.body(pushed.two, pushed.one).partition(b"\n")
    refused(pushed, pushes, head + b"\n" + DAMAGE[damage](stream))


@pytest.mark.parametrize(
    "branch",
    ["", "a..b", "/x", "x/", "x.lock", "-x", "a b", "../../zq", "a\\b", "x\x00", "main/x"],
)
def test_a_bad_branch_name_is_422(pushed, pushes, branch):
    refused(pushed, pushes, pushed.body(pushed.one, branch=branch))


@pytest.mark.parametrize("length", [300, 60_000])
def test_a_very_long_branch_name_is_422_quickly(pushed, pushes, length):
    body = pushed.body(pushed.one, branch="z" * length)
    start = time.monotonic()
    refused(pushed, pushes, body)
    assert time.monotonic() - start < 5


@pytest.mark.parametrize("role, status", [(None, 404), ("read", 403)])
def test_the_right_to_push_counts_when_the_branch_moves(pushed, pushes, role, status):
    from forge import db

    bob = pushed.member("bob", "write")
    body = pushed.body(pushed.two, pushed.one)
    request = head(pushed.path + "/push", bob, len(body))
    with open_socket(pushed.server, request + body[: len(body) // 2]) as sock:
        time.sleep(0.5)  # bob was let in, and the server waits for the rest
        with pushed.server.pool.connection() as conn:
            db.set_role(conn, pushed.id, db.find_user(conn, "bob")[0].id, role)
        sock.sendall(body[len(body) // 2 :])
        assert status_of(sock) == status
    assert pushed.branches() == {"main": pushed.one} and len(pushes()) == 1


def bad_lines(one):
    """Bodies that would push `one` to a new branch dev, each but for its one fault."""
    fields = {"branch": "dev", "old": None, "new": one, "force": False}
    good = line(**fields)

    def with_line(**changed):
        return line(**{**fields, **changed}) + NO_OBJECTS

    def without(key):
        kept = {k: v for k, v in fields.items() if k != key}
        # without "new" it reads as a delete, which objects after it would spoil anyway
        return json.dumps(kept).encode() + b"\n" + (b"" if key == "new" else NO_OBJECTS)

    return {
        "no line": b"",
        "no newline": line(branch="old", old=one, new=None)[:-1],  # a delete of `old`
        "too long": b'{"zq":"' + b"x" * 70_000 + b'",' + good[1:] + NO_OBJECTS,
        "not json": b"zq\n" + NO_OBJECTS,
        "not text": b"\xff\xfe\n" + NO_OBJECTS,
        "not an object": b"[1]\n" + NO_OBJECTS,
        "both null": line(branch="dev", new=None),
        "branch 5": with_line(branch=5),
        "old 5": with_line(old=5),
        "old short": with_line(old="abc"),
        "new word": with_line(new="main"),
        "new upper": with_line(new="A" * 40),
        "force text": with_line(force="yes"),
        "deep": b"[" * 60_000 + b"\n" + NO_OBJECTS,
        "very deep": b"[" * MIB + b"\n",
        **{f"no {key}": without(key) for key in fields},
    }


@pytest.mark.parametrize("bad", bad_lines(ABSENT))
def test_a_bad_first_line_is_422(pushed, pushes, bad):
    assert pushed.push(pushed.one, branch="old").status == 200
    before = pushes()
    reply = post(pushed, "push", body=bad_lines(pushed.one)[bad])
    assert reply.status == 422 and set(reply.json) == {"error"}, reply.body
    assert pushed.branches() == {"main": pushed.one, "old": pushed.one} and pushes() == before


def test_the_line_the_bad_ones_are_made_from_is_accepted(pushed):
    body = line(branch="dev", new=pushed.one) + NO_OBJECTS
    assert post(pushed, "push", body=body).status == 200


def test_a_delete_followed_by_bytes_is_422(pushed, pushes):
    assert pushed.push(pushed.one, branch="dev").status == 200
    body = pushed.body(None, pushed.one, "dev") + NO_OBJECTS
    assert post(pushed, "push", body=body).status == 422
    assert set(pushed.branches()) == {"main", "dev"} and len(pushes()) == 2


def test_an_object_over_50_mib_unpacked_is_413(pushed, pushes):
    whole = b"blob %d\x00" % (50 * MIB + 1) + bytes(50 * MIB + 1)
    data = zlib.compress(whole)
    record = hashlib.sha1(whole).digest() + len(data).to_bytes(4, "big") + data
    stream = b"TGITOBJ1\n" + record + bytes(20) + (1).to_bytes(4, "big")
    refused(pushed, pushes, line(old=pushed.one, new=pushed.one) + stream, status=413)


# --- limits -----------------------------------------------------------------------


def test_the_limits_have_the_contract_values():
    from forge import app

    assert (app.PUSH_LIMIT, app.JSON_LIMIT, app.STALL) == (100 * MIB, MIB, 30)


def pieces(body):
    return (body[n : n + 700] for n in range(0, len(body), 700))


@pytest.mark.parametrize("chunked", [False, True])
@pytest.mark.parametrize("endpoint", ["login", "fetch", "repos", "push"])
def test_a_body_over_the_limit_is_413(make_server, make_shop, monkeypatch, endpoint, chunked):
    from forge import app

    monkeypatch.setattr(app, "PUSH_LIMIT", 5000)
    monkeypatch.setattr(app, "JSON_LIMIT", 3000)
    shop = make_shop(make_server())
    path = {"login": "/api/login", "repos": "/api/repos"}.get(endpoint, f"{shop.path}/{endpoint}")
    body = line() + b"x" * 20_000 if endpoint == "push" else b" " * 20_000 + b"{}"
    reply = shop.server.request(
        "POST", path, body=pieces(body) if chunked else body, token=shop.ada,
        headers={"Content-Type": "application/json"},
    )
    assert reply.status == 413 and set(reply.json) == {"error"}
    assert reply.headers.get("connection", "").lower() != "close"


def test_a_body_of_exactly_the_json_limit_passes(make_server, make_shop, monkeypatch):
    from forge import app

    monkeypatch.setattr(app, "JSON_LIMIT", 3000)
    shop = make_shop(make_server())
    body = b'{"name":"lib"}'.ljust(3000)
    headers = {"Content-Type": "application/json"}
    made = shop.server.request("POST", "/api/repos", body=body, token=shop.ada, headers=headers)
    assert made.status == 201


# --- raw connections --------------------------------------------------------------


def head(path, token, length, method="POST"):
    lines = [f"{method} {path} HTTP/1.1", "Host: x", f"Content-Length: {length}"]
    if token:
        lines.append(f"Authorization: Bearer {token}")
    return "\r\n".join([*lines, "", ""]).encode()


def open_socket(server, data):
    sock = socket.create_connection(("127.0.0.1", server.port), timeout=10)
    sock.sendall(data)
    return sock


def status_of(sock):
    found = b""
    while b"\r\n" not in found:
        more = sock.recv(4096)
        assert more, "the server closed without an answer"
        found += more
    return int(found.split()[1])


@pytest.mark.parametrize("what", ["push", "login"])
def test_a_stalled_body_is_408(make_server, make_shop, monkeypatch, what):
    from forge import app

    monkeypatch.setattr(app, "STALL", 0.5)
    shop = make_shop(make_server())
    path = f"{shop.path}/push" if what == "push" else "/api/login"
    with open_socket(shop.server, head(path, shop.ada, 1000) + b'{"a') as sock:
        assert status_of(sock) == 408


def test_a_slow_body_that_never_stalls_is_accepted(make_server, make_shop, monkeypatch):
    from forge import app

    monkeypatch.setattr(app, "STALL", 1.0)
    shop = make_shop(make_server())
    body = shop.body(shop.commit({"a": b"a\n"}))
    step = len(body) // 5 + 1
    with open_socket(shop.server, head(f"{shop.path}/push", shop.ada, len(body))) as sock:
        for start in range(0, len(body), step):
            time.sleep(0.35)  # 1.75 s in all
            sock.sendall(body[start : start + step])
        assert status_of(sock) == 200


@pytest.mark.parametrize(
    "who, method, suffix, status",
    [
        (None, "POST", "/push", 401),
        ("junk", "POST", "/push", 401),
        (None, "POST", "/fetch", 401),
        (None, "PUT", "/collaborators/eve", 401),
        (None, "POST", None, 401),  # POST /api/repos
        (("bob", "read"), "POST", "/push", 403),
        (("bob", "write"), "PUT", "/collaborators/eve", 403),
        (("eve", None), "POST", "/push", 404),
        (("eve", None), "POST", "/fetch", 404),
    ],
)
def test_a_refusal_does_not_wait_for_the_body(shop, who, method, suffix, status):
    token = shop.member(*who) if isinstance(who, tuple) else who
    path = "/api/repos" if suffix is None else shop.path + suffix
    with open_socket(shop.server, head(path, token, 900_000, method)) as sock:
        assert status_of(sock) == status  # STALL is 30 s, this socket waits 10


@pytest.mark.parametrize("token, status", [(None, 401), ("ada", 413)])
def test_the_answer_is_readable_while_the_client_still_sends(
    make_server, make_shop, monkeypatch, token, status
):
    from forge import app

    monkeypatch.setattr(app, "PUSH_LIMIT", 5000)
    shop = make_shop(make_server())
    body = line() + bytes(20 * MIB)
    path = shop.path + "/push"
    reply = shop.server.request("POST", path, body=body, token=shop.ada if token else None)
    assert reply.status == status and reply.json["error"]


def test_a_client_that_leaves_during_an_upload_does_no_harm(pushed, pushes):
    body = pushed.body(pushed.two, pushed.one)
    for _ in range(3):
        with open_socket(pushed.server, head(pushed.path + "/push", pushed.ada, len(body))) as sock:
            sock.sendall(body[: len(body) // 2])
    time.sleep(0.3)
    assert pushed.branches() == {"main": pushed.one} and len(pushes()) == 1
    assert pushed.push(pushed.two, pushed.one).status == 200


def test_a_client_that_leaves_during_a_fetch_gets_the_generator_closed(pushed, monkeypatch):
    closed = threading.Event()

    def endless():
        try:
            for _ in range(2000):  # about 20 s: a server that never closes it fails
                yield bytes(16_384)
                time.sleep(0.01)
        finally:
            closed.set()

    made = []  # kept alive, so that only a real close() runs the `finally`
    monkeypatch.setattr(pushed.server.storage, "fetch", lambda *a, **kw: made.append(endless()) or made[0])
    body = json.dumps({"want": [pushed.one], "have": []}).encode()
    request = head(pushed.path + "/fetch", pushed.ada, len(body)) + body
    with open_socket(pushed.server, request) as sock:
        assert status_of(sock) == 200
    assert closed.wait(8)
    assert pushed.branches() == {"main": pushed.one}


def test_the_server_survives_clients_that_connect_and_reset(server):
    reset = struct.pack("HH", 1, 0)  # SO_LINGER on, 0 seconds: close() sends RST
    for _ in range(1000):
        sock = socket.socket()
        sock.settimeout(10)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, reset)
        sock.connect(("127.0.0.1", server.port))
        sock.close()
    assert server.request("GET", "/api/nothing").status == 404


def test_an_error_during_a_fetch_answer_leaves_it_incomplete(pushed, monkeypatch):
    def broken(*args, **kwargs):
        def stream():
            yield b"TGITOBJ1\n"
            yield bytes(100)
            raise OSError("zq the disk went away")

        return stream()

    monkeypatch.setattr(pushed.server.storage, "fetch", broken)
    try:
        reply = post(pushed, "fetch", json={"want": [pushed.one], "have": []})
    except (http.client.IncompleteRead, ConnectionError):
        pass
    else:
        assert reply.body == b"TGITOBJ1\n" + bytes(100)  # nothing was added: no end
    monkeypatch.undo()
    assert pushed.branches() == {"main": pushed.one}


def test_no_connection_is_held_during_an_upload_or_a_lock_wait(make_server, make_shop, small_pool):
    from tgit.refs import hold_branch

    shop = make_shop(make_server(use=small_pool))
    body = shop.body(shop.commit({"a": b"a\n"}))

    def others_are_served():
        time.sleep(0.5)
        assert shop.server.request("GET", shop.path, token=shop.ada).status == 200

    with open_socket(shop.server, head(shop.path + "/push", shop.ada, len(body))) as sock:
        sock.sendall(body[:40])
        others_are_served()
        with hold_branch(shop.folder, "main"):
            sock.sendall(body[40:])
            others_are_served()
        assert status_of(sock) == 200
