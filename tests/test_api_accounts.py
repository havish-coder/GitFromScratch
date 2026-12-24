"""M5 HTTP API: accounts, tokens and the faults that any route can meet (m5.md, section 5)."""

import pytest

pytest_plugins = ["forge_fixtures"]

GOOD = "correct horse"  # forge_fixtures.PASSWORD


def user(name, password=GOOD):
    return {"name": name, "password": password}


def test_sign_up_then_the_name_is_taken(server):
    made = server.request("POST", "/api/users", json=user("ada"))
    assert (made.status, made.json) == (201, {"name": "ada"})
    again = server.request("POST", "/api/users", json=user("ada", "another password"))
    assert (again.status, again.json["reason"]) == (409, "taken")
    assert again.json["error"]


@pytest.mark.parametrize(
    "body",
    [
        user("Zq-Upper"),
        user("zq.dot"),
        user("zq_under"),
        user("-zqfirst"),
        user("zq/slash"),
        user("z" * 40),
        user("settings"),
        user("con"),
        user("zqname", "zqshort"),
        user("zqname", "zqlong" * 40),
        user("zqname", 1234567890),
        {"name": "zqname"},
        {"password": "zqsecret-value"},
        ["zqname", "zqsecret-value"],
    ],
)
def test_bad_sign_up_is_422_and_nothing_sent_is_repeated(server, body):
    reply = server.request("POST", "/api/users", json=body)
    assert reply.status == 422 and set(reply.json) == {"error"}
    values = body.values() if isinstance(body, dict) else body
    for value in values:
        if str(value) not in ("con", "settings"):  # ordinary words the rule may use
            assert str(value).encode() not in reply.body


@pytest.mark.parametrize("path", ["/api/users", "/api/login"])
@pytest.mark.parametrize("body", [b"", b"{zqsecret", b"\xff\xfe", b"[" * 100_000, b"null"])
def test_a_body_that_is_not_json_is_422(server, path, body):
    headers = {"Content-Type": "application/json"}
    reply = server.request("POST", path, body=body, headers=headers)
    assert reply.status == 422 and set(reply.json) == {"error"}
    assert b"zqsecret" not in reply.body


def test_login_gives_a_token_that_logout_ends(server, account):
    other = account("ada")
    reply = server.request("POST", "/api/login", json=user("ada"))
    assert reply.status == 200
    token = reply.json["token"]
    made = server.request("POST", "/api/repos", json={"name": "one"}, token=token)
    assert made.status == 201
    out = server.request("POST", "/api/logout", token=token)
    assert (out.status, out.body) == (204, b"")
    after = server.request("POST", "/api/repos", json={"name": "two"}, token=token)
    assert after.status == 401
    still = server.request("POST", "/api/repos", json={"name": "two"}, token=other)
    assert still.status == 201


def test_wrong_password_and_unknown_name_get_the_same_answer(server, account):
    account("ada")
    tries = [user("ada", "wrong password"), user("nobody"), user("Not A Name")]
    replies = [server.request("POST", "/api/login", json=body) for body in tries]
    assert [r.status for r in replies] == [401, 401, 401]
    assert len({r.body for r in replies}) == 1 and set(replies[0].json) == {"error"}


@pytest.mark.parametrize(
    "header",
    [None, "", "Bearer", "Basic {t}", "Token {t}", "Bearer{t}", "Bearer {t} more", "{t}",
     "Bearer unknown-token", "Bearer \xe9"],
)
def test_no_valid_token_is_401_with_www_authenticate(server, account, header):
    token = account("ada")
    headers = {} if header is None else {"Authorization": header.format(t=token)}
    reply = server.request("POST", "/api/logout", headers=headers)
    assert reply.status == 401 and set(reply.json) == {"error"}
    assert reply.headers["www-authenticate"].startswith("Bearer")


def test_an_expired_token_is_401(server, account):
    reply = server.request("POST", "/api/logout", token=account("ada", expired=True))
    assert reply.status == 401
    assert reply.headers["www-authenticate"].startswith("Bearer")


def test_a_cookie_logs_nobody_in(server, account):
    token = account("ada")
    cookie = {"Cookie": f"token={token}; Authorization=Bearer {token}"}
    assert server.request("POST", "/api/logout", headers=cookie).status == 401


@pytest.mark.parametrize(
    "method, path, status",
    [
        ("GET", "/api/nothing", 404),
        ("GET", "/", 404),
        ("GET", "/docs", 404),
        ("GET", "/redoc", 404),
        ("GET", "/openapi.json", 404),
        ("POST", "/api/users/", 404),  # a trailing slash is no redirect
        ("GET", "/api/users", 405),
        ("DELETE", "/api/login", 405),
        ("POST", "/api/repos/ada/shop/refs", 405),
    ],
)
def test_unknown_path_and_wrong_method(server, method, path, status):
    reply = server.request(method, path)
    assert reply.status == status and set(reply.json) == {"error"}
    assert "location" not in reply.headers
