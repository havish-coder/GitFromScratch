"""M5 HTTP API: repos, roles, collaborators and faults behind them (m5.md, section 5)."""

import psycopg
import psycopg_pool
import pytest

pytest_plugins = ["forge_fixtures"]


def create(server, token, name):
    return server.request("POST", "/api/repos", json={"name": name}, token=token)


def test_create_makes_the_repo_and_its_folder(server, shop, git, scratch):
    reply = create(server, shop.ada, "lib")
    assert (reply.status, reply.json) == (201, {"owner": "ada", "name": "lib"})
    head = git("--git-dir", str(shop.folder), "symbolic-ref", "HEAD", cwd=scratch)
    assert head == b"refs/heads/main\n"


def test_a_name_is_taken_per_owner(server, shop, account):
    again = create(server, shop.ada, "shop")
    assert (again.status, again.json["reason"]) == (409, "taken")
    assert create(server, account("bob"), "shop").status == 201


@pytest.mark.parametrize(
    "name",
    ["", "Zq", "-zq", "zq.", "zq.git", "zq.lock", "zq..zq", "zq/zq", "zq zq", "z" * 40, "nul",
     "con.txt", 7, None],
)
def test_bad_repo_name_is_422(server, account, name):
    reply = create(server, account("ada"), name)
    assert reply.status == 422 and set(reply.json) == {"error"}
    if isinstance(name, str) and "zq" in name.lower():
        assert name.encode() not in reply.body


@pytest.mark.parametrize("role", ["read", "write", "admin"])
def test_get_tells_the_role(server, shop, role):
    reply = server.request("GET", shop.path, token=shop.member("bob", role))
    assert (reply.status, reply.json) == (200, {"owner": "ada", "name": "shop", "role": role})


def test_the_owner_is_admin(server, shop):
    assert server.request("GET", shop.path, token=shop.ada).json["role"] == "admin"


# endpoint: (method, suffix, role needed, success)
ENDPOINTS = {
    "get": ("GET", "", "read", 200),
    "refs": ("GET", "/refs", "read", 200),
    "fetch": ("POST", "/fetch", "read", 200),
    "push": ("POST", "/push", "write", 200),
    "collaborators": ("PUT", "/collaborators/eve", "admin", 204),
}
RANK = {None: 0, "read": 1, "write": 2, "admin": 3}
ACTORS = {"nobody": None, "stranger": None, "reader": "read", "writer": "write",
          "admin": "admin", "owner": "admin"}


def call(shop, endpoint, path, token, tip):
    method, suffix, _, _ = ENDPOINTS[endpoint]
    body = shop.body(tip, branch="topic") if endpoint == "push" else None
    json = {"fetch": {"want": [tip], "have": []}, "collaborators": {"role": "read"}}
    return shop.server.request(
        method, path + suffix, json=json.get(endpoint), body=body, token=token
    )


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("actor", ACTORS)
def test_who_may_do_what(shop, account, endpoint, actor):
    account("eve")
    tip = shop.commit({"a": b"a\n"})
    assert shop.push(tip).status == 200
    token = None
    if actor == "owner":
        token = shop.ada
    elif actor != "nobody":
        token = shop.member(actor, ACTORS[actor])
    reply = call(shop, endpoint, shop.path, token, tip)
    _, _, needed, success = ENDPOINTS[endpoint]
    if actor == "nobody":
        assert reply.status == 401
        assert reply.headers["www-authenticate"].startswith("Bearer")
    elif actor == "stranger":
        assert reply.status == 404
        for path in ("/api/repos/ada/nothing", "/api/repos/nobody/shop"):
            absent = call(shop, endpoint, path, token, tip)
            assert (absent.status, absent.body) == (reply.status, reply.body)
    elif RANK[ACTORS[actor]] < RANK[needed]:
        assert reply.status == 403 and set(reply.json) == {"error"}
    else:
        assert reply.status == success, reply.body


def test_collaborator_is_set_changed_and_removed(server, shop, account):
    bob = account("bob")
    url = shop.path + "/collaborators/bob"
    for role in ("read", "write", "admin", None):
        reply = server.request("PUT", url, json={"role": role}, token=shop.ada)
        assert (reply.status, reply.body) == (204, b"")
        seen = server.request("GET", shop.path, token=bob)
        if role is None:
            assert seen.status == 404
        else:
            assert seen.json["role"] == role


@pytest.mark.parametrize(
    "who, json, status, extra",
    [
        ("ada", {"role": "read"}, 409, {"reason": "owner"}),
        ("ada", {"role": None}, 409, {"reason": "owner"}),
        ("nobody", {"role": "read"}, 404, {"error": "no such user"}),
        ("%00", {"role": "read"}, 404, {"error": "no such user"}),
        ("bob", {"role": "owner"}, 422, {}),
        ("bob", {"role": ""}, 422, {}),
        ("bob", {"role": 3}, 422, {}),
        ("bob", {}, 422, {}),  # a missing role must not remove one
    ],
)
def test_collaborator_refusals_change_nothing(server, shop, who, json, status, extra):
    bob = shop.member("bob", "write")
    url = f"{shop.path}/collaborators/{who}"
    reply = server.request("PUT", url, json=json, token=shop.ada)
    assert reply.status == status
    assert extra.items() <= reply.json.items()
    assert server.request("GET", shop.path, token=bob).json["role"] == "write"


@pytest.mark.parametrize("path", ["/api/repos/ada/%00", "/api/repos/%00/shop"])
def test_an_impossible_repo_name_in_the_path_is_404(server, shop, path):
    assert server.request("GET", path, token=shop.ada).status == 404


# --- faults ----------------------------------------------------------------------

INSIDE = r"C:\Users\zq\data\repos\1\refs\heads\main.lock"


def fail_with(error):
    def fail(*args, **kwargs):
        raise error

    return fail


def quiet(reply):
    """An error text that says nothing about the inside."""
    assert set(reply.json) == {"error"}
    for hint in (b"zq", b"C:", b".lock", b"\\\\", b"Traceback", b"Error("):
        assert hint not in reply.body


def test_no_row_stays_if_the_folder_cannot_be_made(server, account, monkeypatch):
    ada = account("ada")
    monkeypatch.setattr(server.storage, "create", fail_with(OSError(f"disk full: {INSIDE}")))
    reply = create(server, ada, "shop")
    assert reply.status == 500
    quiet(reply)
    assert server.request("GET", "/api/repos/ada/shop", token=ada).status == 404
    monkeypatch.undo()
    assert create(server, ada, "shop").status == 201


def test_an_unexpected_exception_is_a_500_that_says_nothing(server, shop, monkeypatch):
    monkeypatch.setattr(server.storage, "refs", fail_with(RuntimeError(f"zq {INSIDE}")))
    reply = server.request("GET", shop.path + "/refs", token=shop.ada)
    assert reply.status == 500
    quiet(reply)


def test_busy_is_503_without_the_path(server, shop, monkeypatch):
    from tgit.repo import Busy

    busy = Busy(f"{INSIDE} exists: delete it if no tgit or git is running")
    monkeypatch.setattr(server.storage, "push", fail_with(busy))
    reply = shop.push(shop.commit({"a": b"a\n"}))
    assert reply.status == 503
    quiet(reply)


@pytest.mark.parametrize("error", [psycopg.OperationalError, psycopg_pool.PoolTimeout])
def test_an_unreachable_database_is_503(server, account, monkeypatch, error):
    ada = account("ada")
    monkeypatch.setattr(server.pool, "connection", fail_with(error(f"zq {INSIDE}")))
    reply = server.request("GET", "/api/repos/ada/shop", token=ada)
    assert reply.status == 503
    quiet(reply)


@pytest.mark.parametrize(
    "error, status",
    [(psycopg.OperationalError, 503), (psycopg.errors.CheckViolation, 500)],
)
def test_a_database_error_is_logged_by_type_without_its_text(
    server, account, monkeypatch, caplog, error, status
):
    ada = account("ada")
    monkeypatch.setattr(server.pool, "connection", fail_with(error("zqmarker row content")))
    assert server.request("GET", "/api/repos/ada/shop", token=ada).status == status
    assert error.__name__ in caplog.text and "zqmarker" not in caplog.text


def patch_add_push(monkeypatch, replacement):
    """Whichever way the app imported it."""
    from forge import app, db

    monkeypatch.setattr(db, "add_push", replacement)
    if hasattr(app, "add_push"):
        monkeypatch.setattr(app, "add_push", replacement)


@pytest.mark.parametrize("error, status", [(psycopg.OperationalError, 503), (RuntimeError, 500)])
def test_a_branch_does_not_move_if_its_row_cannot_be_written(shop, monkeypatch, error, status):
    tip = shop.commit({"a": b"a\n"})
    patch_add_push(monkeypatch, fail_with(error(f"zq {INSIDE}")))
    reply = shop.push(tip)
    assert reply.status == status
    quiet(reply)
    assert shop.branches() == {}


def test_a_failed_commit_after_the_branch_moved_is_200_and_logged(shop, monkeypatch, caplog):
    import contextlib

    from forge import db

    tip = shop.commit({"a": b"a\n"})
    marked, failed, real_add = [], [], db.add_push
    real_connection = shop.server.pool.connection

    def add_push(conn, *args, **kwargs):
        marked.append(conn)
        return real_add(conn, *args, **kwargs)

    def lost(*args):
        failed.append(True)
        raise psycopg.OperationalError("zq connection lost")

    @contextlib.contextmanager
    def connection(*args, **kwargs):
        with real_connection(*args, **kwargs) as conn:
            real_commit = conn.commit
            conn.commit = lambda: lost() if conn in marked else real_commit()
            try:
                yield conn
                if conn in marked and not failed:
                    lost()  # the commit at the end of the block
            finally:
                del conn.commit
                if conn in marked:
                    marked.remove(conn)

    patch_add_push(monkeypatch, add_push)
    monkeypatch.setattr(shop.server.pool, "connection", connection)
    reply = shop.push(tip)
    assert failed, "the commit of the row was never tried"
    assert (reply.status, reply.json) == (200, {"branch": "main", "old": None, "new": tip})
    assert any(record.levelname in ("WARNING", "ERROR", "CRITICAL") for record in caplog.records)
    assert "OperationalError" in caplog.text and "zq connection lost" not in caplog.text
    monkeypatch.undo()
    assert shop.branches() == {"main": tip}
