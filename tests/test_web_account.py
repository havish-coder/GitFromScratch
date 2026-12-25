"""M6 pages: accounts, home, people, headers and errors (m6-web.md, sections 2 and 3).

Pages are checked by meaning (status, headers, forms, words), never by their exact HTML.
"""

import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit

import psycopg
import psycopg_pool
import pytest

pytest_plugins = ["forge_fixtures"]

PASSWORD = "correct horse"
CSP = (
    "default-src 'none'; style-src 'self'; font-src 'self'; img-src 'self'; "
    "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)
MONTH = 30 * 24 * 60 * 60
FORM = "application/x-www-form-urlencoded"
LIMIT = 64 * 1024
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source",
        "track", "wbr"}
URL_ATTRS = ("href", "src", "action", "formaction", "srcset", "data", "poster", "background")


# --- reading a page ---------------------------------------------------------------


class Node:
    def __init__(self, tag, attrs, parent=None):
        self.tag, self.attrs, self.parent = tag, attrs, parent
        self.children = []  # Nodes and text

    def walk(self):
        yield self
        for child in self.children:
            if isinstance(child, Node):
                yield from child.walk()

    def all(self, tag):
        return [node for node in self.walk() if node.tag == tag]

    def text(self):
        """The words a reader sees; of a <select> only the chosen option."""
        if self.tag in ("script", "style"):
            return ""
        if self.tag == "select":
            options = self.all("option")
            chosen = [o for o in options if "selected" in o.attrs] or options[:1]
            return " ".join(o.text() for o in chosen)
        return " ".join(c.text() if isinstance(c, Node) else c for c in self.children)


class Tree(HTMLParser):
    def __init__(self, data):
        super().__init__(convert_charrefs=True)
        self.root = self.at = Node("#root", {})
        self.feed(data.decode("utf-8"))  # a page that isn't UTF-8 fails here
        self.close()

    def handle_starttag(self, tag, attrs):
        node = Node(tag, {name: value or "" for name, value in attrs}, self.at)
        self.at.children.append(node)
        if tag not in VOID:
            self.at = node

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        node = self.at
        while node.parent is not None and node.tag != tag:
            node = node.parent
        if node.parent is not None:
            self.at = node.parent

    def handle_data(self, data):
        self.at.children.append(data)


def words(reply):
    return " ".join(Tree(reply.body).root.text().split())


def has_word(text, word):
    return re.search(rf"(?<![\w-]){re.escape(word)}(?![\w-])", text) is not None


def forms(reply, path=None, at="/"):
    """The POST forms of a page, or those that post to `path`. `at` is the page's address."""
    found = []
    for form in Tree(reply.body).root.all("form"):
        if form.attrs.get("method", "get").lower() != "post":
            continue
        if path is None or urlsplit(urljoin(at, form.attrs.get("action") or at)).path == path:
            found.append(form)
    return found


def the_form(reply, path, at="/"):
    found = forms(reply, path, at)
    assert found, f"no POST form for {path}"
    return found[0]


def fields(form):
    """{name: type} of what the form sends; type is "select" for a <select>."""
    found = {}
    for node in form.walk():
        if node.tag in ("input", "select", "textarea", "button") and node.attrs.get("name"):
            kind = node.attrs.get("type", "text") if node.tag == "input" else node.tag
            found[node.attrs["name"]] = kind.lower()
    return found


def choices(form, name):
    """The values a form offers for `name` (options, radios or buttons)."""
    found = set()
    for node in form.walk():
        if node.tag == "select" and node.attrs.get("name") == name:
            found |= {o.attrs.get("value", o.text().strip()) for o in node.all("option")}
        elif node.tag in ("input", "button") and node.attrs.get("name") == name:
            found.add(node.attrs.get("value", ""))
    return found


def row_of(reply, wanted, others):
    """The words around `wanted`: its largest element that holds none of `others`."""
    tree = Tree(reply.body).root
    for node in tree.walk():
        if any(isinstance(c, str) and has_word(c, wanted) for c in node.children):
            if node.tag in ("title", "option"):
                continue
            while node.parent and not any(has_word(node.parent.text(), o) for o in others):
                node = node.parent
            return node.text()
    raise AssertionError(f"{wanted} isn't on the page")


def repo_links(reply, repos):
    """Which of `repos` ("owner/name") the page links to, in the order of the page."""
    found = []
    for link in Tree(reply.body).root.all("a"):
        path = urlsplit(link.attrs.get("href", "")).path.strip("/")
        if path in repos and path not in found:
            found.append(path)
    return found


def repo_row(reply, repo, repos):
    """The words around the link to `repo`, up to where another repo's link would come in."""
    others = {f"/{r}" for r in repos if r != repo}
    node = next(n for n in Tree(reply.body).root.all("a") if n.attrs.get("href") == f"/{repo}")
    while node.parent and not any(a.attrs.get("href") in others for a in node.parent.all("a")):
        node = node.parent
    return node.text()


def check_page(reply, status=200):
    """What holds for every page, whatever it shows."""
    assert reply.status == status, (reply.status, reply.body[:500])
    assert reply.headers["content-type"].lower().startswith("text/html")
    assert reply.headers["content-security-policy"] == CSP
    assert reply.headers["x-content-type-options"] == "nosniff"
    assert reply.headers["referrer-policy"] == "same-origin"
    assert reply.headers["cache-control"] == "no-store"
    lower = reply.body.lower()
    assert b"<script" not in lower and b"<style" not in lower and b"traceback" not in lower
    for node in Tree(reply.body).root.walk():
        assert "style" not in node.attrs, f"inline style on <{node.tag}>"
        assert not [name for name in node.attrs if name.startswith("on")]
        for name in URL_ATTRS:
            url = urlsplit(node.attrs.get(name, "").strip())
            assert (url.scheme, url.netloc) == ("", ""), f"{name}={node.attrs[name]!r}"
    return reply


# --- asking -----------------------------------------------------------------------


def cookie(token):
    return {"Cookie": f"tinyforge={token}"}


def get(site, path, token=None):
    return site.request("GET", path, headers=cookie(token) if token else None)


def post(site, path, data=None, token=None, origin="same", body=None):
    """A form post as a browser sends it. origin=None sends no Origin header."""
    headers = {"Content-Type": FORM}
    if origin == "same":
        origin = f"http://127.0.0.1:{site.port}"
    if origin is not None:
        headers["Origin"] = origin
    if token:
        headers.update(cookie(token))
    if body is None:
        body = urlencode(data or {}).encode()
    return site.request("POST", path, body=body, headers=headers)


def set_cookie(reply):
    """(value, attributes) of the tinyforge cookie; the names are lower case."""
    header = reply.headers["set-cookie"]
    first, *rest = header.split(";")
    name, _, value = first.strip().partition("=")
    assert name == "tinyforge", header
    attrs = {}
    for part in rest:
        key, _, given = part.strip().partition("=")
        attrs[key.lower()] = given.lower() if key.lower() == "samesite" else given
    return value.strip('"'), attrs


def signed_in_as(site, token):
    reply = site.request("GET", "/api/repos/nobody/nothing", token=token)
    assert reply.status in (401, 404), reply.status
    return reply.status == 404


def check_303(reply):
    assert reply.status == 303, (reply.status, reply.body[:500])
    assert reply.headers["content-security-policy"] == CSP
    assert reply.headers["x-content-type-options"] == "nosniff"
    assert reply.headers["referrer-policy"] == "same-origin"
    assert reply.headers["cache-control"] == "no-store"


def assert_redirect(reply, location):
    check_303(reply)
    assert reply.headers["location"] == location


def assert_to_login(reply, wanted=None):
    """303 to /login, with `next` = wanted, or (None) without any `next`."""
    check_303(reply)
    url = urlsplit(reply.headers["location"])
    assert (url.scheme, url.netloc, url.path) == ("", "", "/login")
    assert parse_qs(url.query).get("next") == (None if wanted is None else [wanted])


def count(pool, table):
    with pool.connection() as conn:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def snapshot(pool):
    with pool.connection() as conn:
        return [
            sorted(conn.execute(f"SELECT * FROM {table}").fetchall())
            for table in ("users", "tokens", "repos", "collaborators")
        ]


def add_repo(pool, owner, name, **roles):
    """A row for owner/name (the users must exist), with these collaborators."""
    from forge import db

    with pool.connection() as conn:
        repo = db.add_repo(conn, db.find_user(conn, owner)[0].id, name)
        for user, role in roles.items():
            db.set_role(conn, repo.id, db.find_user(conn, user)[0].id, role)
    return repo


def roles_of(pool, repo_id):
    with pool.connection() as conn:
        rows = conn.execute(
            "SELECT users.name, role FROM collaborators JOIN users ON users.id = user_id"
            " WHERE repo_id = %s",
            (repo_id,),
        ).fetchall()
    return dict(rows)


# --- sign up, sign in, sign out ----------------------------------------------------


@pytest.mark.parametrize("path", ["/login", "/new/account"])
def test_the_account_forms(site, path):
    reply = check_page(get(site, path))
    form = the_form(reply, path, path)
    assert fields(form)["name"] in ("text", "submit")
    assert fields(form)["password"] == "password"


@pytest.mark.parametrize("path", ["/login", "/new/account"])
def test_somebody_signed_in_is_sent_home_from_the_account_forms(site, account, path):
    assert_redirect(get(site, path, account("ada")), "/")


@pytest.mark.parametrize("path", ["/login", "/new/account"])
def test_a_cookie_that_is_not_valid_still_gets_the_form(site, account, path):
    for token in ("junk", account("ada", expired=True)):
        the_form(check_page(get(site, path, token)), path, path)


def test_sign_up_signs_in_too(site):
    reply = post(site, "/new/account", {"name": "zqada", "password": PASSWORD})
    assert_redirect(reply, "/")
    token, _ = set_cookie(reply)
    assert signed_in_as(site, token)
    assert "zqada" in words(check_page(get(site, "/", token)))
    api = site.request("POST", "/api/login", json={"name": "zqada", "password": PASSWORD})
    assert api.status == 200
    assert PASSWORD.encode() not in reply.body and PASSWORD not in str(reply.headers)


def test_sign_in_gives_the_cookie_with_exactly_these_attributes(site, account):
    account("ada")
    reply = post(site, "/login", {"name": "ada", "password": PASSWORD})
    assert_redirect(reply, "/")
    token, attrs = set_cookie(reply)
    assert attrs == {"httponly": "", "samesite": "lax", "path": "/", "max-age": str(MONTH)}
    assert signed_in_as(site, token)
    check_page(get(site, "/", token))
    assert PASSWORD.encode() not in reply.body and PASSWORD not in str(reply.headers)


def test_sign_up_gives_the_same_cookie_attributes(site):
    reply = post(site, "/new/account", {"name": "ada", "password": PASSWORD})
    assert set_cookie(reply)[1] == {
        "httponly": "", "samesite": "lax", "path": "/", "max-age": str(MONTH)
    }


def test_the_cookie_is_found_among_others(site, account):
    header = {"Cookie": f"a=1; tinyforge={account('ada')}; b=2"}
    check_page(site.request("GET", "/", headers=header))


def test_each_sign_in_is_its_own_token_and_sign_out_ends_only_one(site, account):
    other = account("ada")
    token = set_cookie(post(site, "/login", {"name": "ada", "password": PASSWORD}))[0]
    assert token != other
    home = check_page(get(site, "/", token))
    the_form(home, "/logout")

    reply = post(site, "/logout", token=token)

    assert_redirect(reply, "/login")
    value, attrs = set_cookie(reply)  # the browser is told to forget it too
    assert attrs.get("path") == "/"
    assert value == "" or attrs.get("max-age") == "0" or "1970" in attrs.get("expires", "")
    assert not signed_in_as(site, token), "the token still works as a Bearer token"
    assert_to_login(get(site, "/", token), "/")
    assert signed_in_as(site, other)


@pytest.mark.parametrize("name", ["zqreal", "zqnobody"])
def test_wrong_name_and_wrong_password_look_the_same(site, account, name):
    sent = {"name": name, "password": "zqwrongpassword"}
    unknown = check_page(post(site, "/login", sent), 401)
    account(name)
    wrong = check_page(post(site, "/login", sent), 401)
    assert (unknown.status, unknown.body) == (wrong.status, wrong.body)
    for reply in (unknown, wrong):
        assert "set-cookie" not in reply.headers
        assert "wrong name or password" in words(reply).lower()
        assert b"zqwrongpassword" not in reply.body
        the_form(reply, "/login", "/login")


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"name": "ada"},
        {"password": PASSWORD},
        {"name": "ada", "password": "zqshort"},
        {"name": "ADA", "password": PASSWORD},
        {"name": "a\x00", "password": PASSWORD},
        {"name": "ada", "password": "z" * 201},
    ],
)
def test_a_sign_in_that_cannot_be_right_is_401(site, account, data):
    account("ada")
    reply = check_page(post(site, "/login", data), 401)
    assert "set-cookie" not in reply.headers
    assert b"zqshort" not in reply.body


@pytest.mark.parametrize("body", [b"\xff\xfe", b"name=%FF&password=%FF", b"&&&=", b"{}"])
def test_a_form_that_is_nonsense_is_refused_not_a_fault(site, body):
    reply = post(site, "/login", body=body)
    assert reply.status in (401, 422)
    check_page(reply, reply.status)


@pytest.mark.parametrize(
    "name, password",
    [("Zq", PASSWORD), ("zq.zq", PASSWORD), ("zq_zq", PASSWORD), ("con", PASSWORD),
     ("", PASSWORD), ("zq" * 20, PASSWORD), ("zqok", "zqshort"), ("zqok", "zq" * 101)],
)
def test_a_bad_name_or_password_at_sign_up_is_422_with_the_form(site, pool, name, password):
    reply = check_page(post(site, "/new/account", {"name": name, "password": password}), 422)
    the_form(reply, "/new/account", "/new/account")
    assert "set-cookie" not in reply.headers
    assert password.encode() not in reply.body
    assert count(pool, "users") == 0


@pytest.mark.parametrize(
    "name", ["api", "login", "logout", "new", "settings", "assets", "static"]
)
def test_names_the_pages_use_as_addresses_cannot_be_registered(site, pool, name):
    check_page(post(site, "/new/account", {"name": name, "password": PASSWORD}), 422)
    assert count(pool, "users") == 0


def test_a_taken_name_is_409_with_the_form(site, account, pool):
    account("ada")
    sent = {"name": "ada", "password": "zqanotherpassword"}
    reply = check_page(post(site, "/new/account", sent), 409)
    the_form(reply, "/new/account", "/new/account")
    assert "that name is taken" in words(reply)
    assert "set-cookie" not in reply.headers
    assert b"zqanotherpassword" not in reply.body
    assert count(pool, "users") == 1


HOSTILE = '"\'><zq onzq=1>&zq;'


@pytest.mark.parametrize("path, status", [("/login", 401), ("/new/account", 422)])
def test_a_name_typed_into_a_form_comes_back_escaped(site, path, status):
    reply = check_page(post(site, path, {"name": HOSTILE, "password": PASSWORD}), status)
    assert b"<zq" not in reply.body and b'"\'>' not in reply.body
    assert not Tree(reply.body).root.all("zq")


# --- next --------------------------------------------------------------------------


def sign_in_from(site, path, wanted):
    """Open /login?next=wanted and send its form, as a browser does."""
    page = path if wanted is None else f"{path}?{urlencode({'next': wanted})}"
    reply = check_page(get(site, page))
    form = the_form(reply, path, page)
    data = {
        node.attrs["name"]: node.attrs.get("value", "")
        for node in form.all("input")
        if node.attrs.get("type") == "hidden"
    }
    data.update(name="ada", password=PASSWORD)
    return post(site, urljoin(page, form.attrs.get("action") or page), data)


@pytest.mark.parametrize(
    "wanted",
    ["/", "/ada/shop", "/ada/shop/history?at=main&skip=50", "/ada/shop?path=%FF%20x",
     "/ada/shop?at=a&path=b/c"],
)
def test_sign_in_goes_on_to_next(site, account, wanted):
    account("ada")
    assert_redirect(sign_in_from(site, "/login", wanted), wanted)


BAD_NEXT = [
    "//evil.example",
    "/\\evil",
    "\\\\evil.example",
    "https://evil.example",
    "javascript:alert(1)",
    "evil",
    "",
    "/a\r\nSet-Cookie: x=1",
    "/a\tb",
    "/a\x00b",
    "/a\x7fb",
    "/a\x80b",
    "/\x85/evil.example",
    "/a\x9f",
]


@pytest.mark.parametrize("wanted", [*BAD_NEXT, None])
def test_a_bad_or_missing_next_goes_home(site, account, wanted):
    account("ada")
    reply = sign_in_from(site, "/login", wanted)
    assert_redirect(reply, "/")
    set_cookie(reply)  # exactly our cookie: nothing was injected


@pytest.mark.parametrize("wanted", BAD_NEXT)
def test_a_bad_next_sent_straight_to_the_post_goes_home(site, account, wanted):
    account("ada")
    sent = {"name": "ada", "password": PASSWORD, "next": wanted}
    reply = post(site, "/login?" + urlencode({"next": wanted}), sent)
    assert_redirect(reply, "/")
    set_cookie(reply)


# --- Origin --------------------------------------------------------------------------

POSTS = ["/login", "/new/account", "/logout", "/new/repo", "/ada/shop/people"]


def bad_origins(port):
    return [
        None,
        "null",
        "",
        "http://evil.example",
        f"http://evil.example:{port}",
        f"http://localhost:{port}",
        f"http://127.0.0.1:{port + 1}",
        "http://127.0.0.1",
        f"http://127.0.0.1:{port}.evil.example",
        f"ftp://127.0.0.1:{port}",
        f"127.0.0.1:{port}",
    ]


@pytest.fixture
def stage(account, pool):
    """ada owns shop, bob reads it, cy exists. The token is ada's."""
    token = account("ada")
    account("bob")
    account("cy")
    add_repo(pool, "ada", "shop", bob="read")
    return token


VALID = {
    "/login": {"name": "ada", "password": PASSWORD},
    "/new/account": {"name": "zqnew", "password": PASSWORD},
    "/logout": {},
    "/new/repo": {"name": "zqrepo"},
    "/ada/shop/people": {"user": "cy", "role": "admin"},
}


@pytest.mark.parametrize("path", POSTS)
def test_a_post_from_another_origin_is_403_and_changes_nothing(site, pool, stage, path):
    before = snapshot(pool)
    for origin in bad_origins(site.port):
        reply = post(site, path, VALID[path], token=stage, origin=origin)
        check_page(reply, 403)
        assert "set-cookie" not in reply.headers, origin
        assert snapshot(pool) == before, origin
    assert signed_in_as(site, stage)


@pytest.mark.parametrize("path", POSTS)
def test_signed_out_a_post_from_another_origin_is_403_too(site, pool, stage, path):
    before = snapshot(pool)
    for origin in (None, "null", "http://evil.example"):
        reply = check_page(post(site, path, VALID[path], origin=origin), 403)
        assert "set-cookie" not in reply.headers
    assert snapshot(pool) == before


@pytest.mark.parametrize("path", POSTS)
@pytest.mark.parametrize("origin", ["null", None])
def test_the_origin_is_checked_before_the_body_is_read(site, stage, path, origin):
    connection = site.connect()
    try:
        connection.putrequest("POST", path)
        connection.putheader("Content-Type", FORM)
        connection.putheader("Content-Length", "1000000")  # and not one byte follows
        connection.putheader("Cookie", cookie(stage)["Cookie"])
        if origin is not None:
            connection.putheader("Origin", origin)
        connection.endheaders()
        assert connection.getresponse().status == 403  # waiting for the body times out
    finally:
        connection.close()


def test_an_https_origin_of_the_same_host_is_accepted(site, pool, stage):
    """The contract: `http://<Host>` or `https://<Host>`."""
    reply = post(
        site, "/new/repo", {"name": "lib"}, token=stage, origin=f"https://127.0.0.1:{site.port}"
    )
    assert_redirect(reply, "/ada/lib")


def test_the_origin_is_compared_with_the_host_header(site, stage):
    headers = {"Host": "forge.test:81", "Origin": "http://forge.test:81", "Content-Type": FORM}
    headers.update(cookie(stage))
    reply = site.request("POST", "/new/repo", body=b"name=lib", headers=headers)
    assert_redirect(reply, "/ada/lib")


# --- signed out ----------------------------------------------------------------------

OID = "0123456789" * 4
PAGES = [
    "/",
    "/{repo}",
    "/{repo}?at=main&path=a%20b",
    "/{repo}/history",
    "/{repo}/history?all=1&skip=50",
    "/{repo}/commits/" + OID,
    "/{repo}/people",
]


def wrong_tokens(account):
    return [None, "", "junk", "%00", "\xff\xfe", account("ada", expired=True)]


@pytest.mark.parametrize("page", PAGES)
def test_signed_out_every_page_goes_to_login_whether_the_repo_exists(site, account, stage, page):
    for token in wrong_tokens(account):
        headers = None if token is None else cookie(token)
        for repo in ("ada/shop", "ada/nothing", "nobody/shop"):
            wanted = page.format(repo=repo)
            assert_to_login(site.request("GET", wanted, headers=headers), wanted)


@pytest.mark.parametrize("path", ["/new/repo", "/ada/shop/people", "/ada/nothing/people"])
def test_signed_out_a_post_goes_to_login_without_next(site, account, pool, stage, path):
    tokens = wrong_tokens(account)
    before = snapshot(pool)
    for token in tokens:
        headers = {"Origin": f"http://127.0.0.1:{site.port}", "Content-Type": FORM}
        if token is not None:
            headers.update(cookie(token))
        body = urlencode({"name": "zqrepo", "user": "cy", "role": "admin"}).encode()
        assert_to_login(site.request("POST", path, body=body, headers=headers))
    assert snapshot(pool) == before


def test_the_cookie_alone_does_nothing_on_the_api(site, pool, stage):
    for method, path in [("GET", "/api/repos/ada/shop"), ("POST", "/api/repos"),
                         ("POST", "/api/logout")]:
        reply = site.request(
            method, path, json={"name": "zq"} if method == "POST" else None,
            headers=cookie(stage),
        )
        assert reply.status == 401 and reply.json is not None, (path, reply.status)
    assert signed_in_as(site, stage) and count(pool, "repos") == 1


# --- the switch between /api and the pages -------------------------------------------


def as_sent(reply):
    headers = {name: value for name, value in reply.headers.items() if name != "date"}
    return reply.status, headers, reply.body


API = [  # method, path, send the token, body, status
    ("GET", "/api/repos/ada/shop", True, None, 200),
    ("GET", "/api/repos/ada/shop/refs", True, None, 200),
    ("GET", "/api/repos/ada/shop", False, None, 401),
    ("GET", "/api/repos/ada/nothing", True, None, 404),
    ("GET", "/api", False, None, 404),
    ("GET", "/api/", False, None, 404),
    ("GET", "/api/login/", False, None, 404),
    ("DELETE", "/api/users", False, None, 405),
    ("POST", "/api/repos", True, b"{", 422),
    ("POST", "/api/users", False, b'{"name": 1}', 422),
]


@pytest.mark.parametrize("method, path, signed, body, status", API)
def test_the_api_answers_the_same_through_the_site(
    server, site, stage, method, path, signed, body, status
):
    for repo_id in _repo_ids(site.pool):
        server.storage.create(repo_id)
    token = stage if signed else None
    for headers in (None, {**cookie(stage), "Origin": "http://evil.example"}):
        alone = server.request(method, path, token=token, body=body, headers=headers)
        through = site.request(method, path, token=token, body=body, headers=headers)
        assert alone.status == status
        assert as_sent(through) == as_sent(alone)


def _repo_ids(pool):
    with pool.connection() as conn:
        return [row[0] for row in conn.execute("SELECT id FROM repos").fetchall()]


def test_the_api_still_takes_posts_without_an_origin(site, account):
    reply = site.request("POST", "/api/repos", json={"name": "lib"}, token=account("ada"))
    assert (reply.status, reply.json) == (201, {"owner": "ada", "name": "lib"})


@pytest.mark.parametrize("path", ["/apix", "/apix/repos"])
def test_a_path_that_only_starts_like_api_is_a_page(site, account, path):
    check_page(get(site, path, account("ada")), 404)


# --- home and new repo ---------------------------------------------------------------


def test_an_empty_home_has_the_two_forms(site, account):
    reply = check_page(get(site, "/", account("ada")))
    assert fields(the_form(reply, "/new/repo"))["name"] in ("text", "submit")
    the_form(reply, "/logout")


def test_home_shows_what_the_person_may_see_own_first_with_the_role(site, account, pool):
    for name in ("mia", "abe", "zed"):
        account(name)
    add_repo(pool, "zed", "kite", mia="read")
    add_repo(pool, "mia", "zeta")
    add_repo(pool, "abe", "lamp", mia="write")
    add_repo(pool, "abe", "drum", mia="admin")
    add_repo(pool, "mia", "apple", abe="read")
    add_repo(pool, "abe", "secretzq", zed="admin")
    seen = ["mia/apple", "mia/zeta", "abe/drum", "abe/lamp", "zed/kite"]

    reply = check_page(get(site, "/", account("mia")))

    assert repo_links(reply, [*seen, "abe/secretzq"]) == seen
    assert b"secretzq" not in reply.body
    for repo, role in zip(seen[2:], ["admin", "write", "read"]):
        row = repo_row(reply, repo, seen)
        assert has_word(row, role), (repo, row)
        for other in {"admin", "write", "read"} - {role}:
            assert not has_word(row, other), (repo, row)
    for repo in seen[:2]:  # the owner is admin, or is called the owner
        row = repo_row(reply, repo, seen)
        assert has_word(row, "admin") or has_word(row, "owner"), (repo, row)


def test_a_new_repo_is_made_and_the_browser_sent_there(site, account, git, scratch):
    token = account("ada")
    assert_redirect(post(site, "/new/repo", {"name": "shop"}, token), "/ada/shop")
    assert site.request("GET", "/api/repos/ada/shop", token=token).status == 200
    [folder] = (site.root / "repos").iterdir()
    head = git("--git-dir", str(folder), "symbolic-ref", "HEAD", cwd=scratch)
    assert head == b"refs/heads/main\n"
    assert repo_links(check_page(get(site, "/", token)), ["ada/shop"]) == ["ada/shop"]


@pytest.mark.parametrize("name", ["", "Zq", "zq.git", "zq..zq", "zq/zq", "z" * 40, "nul", HOSTILE])
def test_a_bad_repo_name_is_422_on_the_home_page(site, account, pool, name):
    reply = check_page(post(site, "/new/repo", {"name": name}, account("ada")), 422)
    the_form(reply, "/new/repo")
    assert b"<zq" not in reply.body
    assert count(pool, "repos") == 0


def test_a_taken_repo_name_is_409_on_the_home_page(site, account, pool):
    token = account("ada")
    add_repo(pool, "ada", "shop")
    reply = check_page(post(site, "/new/repo", {"name": "shop"}, token), 409)
    the_form(reply, "/new/repo")
    assert "that name is taken" in words(reply)
    assert repo_links(reply, ["ada/shop"]) == ["ada/shop"]
    assert count(pool, "repos") == 1


# --- people --------------------------------------------------------------------------


@pytest.fixture
def team(account, pool):
    """ada owns shop; bob reads, cy writes, dee is admin; eve is a stranger."""
    tokens = {name: account(name) for name in ("ada", "bob", "cy", "dee", "eve")}
    repo = add_repo(pool, "ada", "shop", bob="read", cy="write", dee="admin")
    return tokens, repo


PEOPLE = "/ada/shop/people"


@pytest.mark.parametrize("who", ["ada", "dee"])
def test_an_admin_sees_owner_and_collaborators_and_the_form(site, team, who):
    tokens, _ = team
    reply = check_page(get(site, PEOPLE, tokens[who]))
    form = the_form(reply, PEOPLE, PEOPLE)
    assert {"user", "role"} <= set(fields(form))
    offered = set().union(*(choices(f, "role") for f in forms(reply, PEOPLE, PEOPLE)))
    assert offered - {""} == {"read", "write", "admin", "none"}  # "" may be a placeholder
    assert has_word(words(reply), "ada")
    assert not has_word(words(reply), "eve")


def test_each_person_is_shown_with_their_role(site, team):
    tokens, _ = team
    reply = check_page(get(site, PEOPLE, tokens["ada"]))
    for name, role in [("bob", "read"), ("cy", "write"), ("dee", "admin")]:
        others = {"bob", "cy", "dee"} - {name}
        row = row_of(reply, name, others)
        assert has_word(row, role), (name, row)


def test_add_change_and_remove(site, team, pool):
    tokens, repo = team
    for role in ("read", "write", "admin", "none"):
        reply = post(site, PEOPLE, {"user": "eve", "role": role}, tokens["ada"])
        assert_redirect(reply, PEOPLE)
        assert roles_of(pool, repo.id).get("eve") == (None if role == "none" else role)
        shown = has_word(words(check_page(get(site, PEOPLE, tokens["ada"]))), "eve")
        assert shown == (role != "none")


def test_an_admin_who_is_not_the_owner_may_change_people(site, team, pool):
    tokens, repo = team
    assert_redirect(post(site, PEOPLE, {"user": "bob", "role": "write"}, tokens["dee"]), PEOPLE)
    assert roles_of(pool, repo.id)["bob"] == "write"


@pytest.mark.parametrize(
    "data, status, text",
    [
        ({"user": "zqnobody", "role": "read"}, 404, "no such user"),
        ({"user": "\x00", "role": "read"}, 404, "no such user"),
        ({"user": HOSTILE, "role": "read"}, 404, "no such user"),
        ({"user": "ada", "role": "read"}, 409, "the owner's role can't be changed"),
        ({"user": "ada", "role": "none"}, 409, "the owner's role can't be changed"),
        ({"user": "bob", "role": "owner"}, 422, ""),
        ({"user": "bob", "role": ""}, 422, ""),
        ({"user": "bob"}, 422, ""),  # a missing role must not remove one
    ],
)
def test_people_refusals_show_the_page_and_change_nothing(site, team, pool, data, status, text):
    tokens, _ = team
    before = snapshot(pool)
    reply = check_page(post(site, PEOPLE, data, tokens["ada"]), status)
    assert text in words(reply)
    if status in (404, 409):
        assert {"user", "role"} <= set(fields(the_form(reply, PEOPLE, PEOPLE)))
        assert has_word(words(reply), "cy")
    assert b"<zq" not in reply.body
    assert snapshot(pool) == before


def test_no_answer_about_people_needs_a_second_connection(make_site, small_pool, team):
    tokens, _ = team
    site = make_site(small_pool)  # a second connection would be waited for in vain: 503
    for data, status in [
        ({"user": "zqnobody", "role": "read"}, 404),
        ({"user": "ada", "role": "read"}, 409),
        ({"user": "bob", "role": "zq"}, 422),
        ({"user": "bob", "role": "write"}, 303),
    ]:
        assert post(site, PEOPLE, data, tokens["ada"]).status == status, data
    check_page(get(site, PEOPLE, tokens["ada"]))


@pytest.mark.parametrize("who", ["bob", "cy"])
def test_read_and_write_may_not_see_or_change_people(site, team, pool, who):
    tokens, _ = team
    before = snapshot(pool)
    for reply in (
        get(site, PEOPLE, tokens[who]),
        post(site, PEOPLE, {"user": who, "role": "admin"}, tokens[who]),
    ):
        check_page(reply, 403)
        assert "this needs the admin role" in words(reply)
        assert not has_word(words(reply), "dee")
    assert snapshot(pool) == before


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_for_a_stranger_the_repo_is_not_there(site, team, pool, method):
    tokens, _ = team
    before = snapshot(pool)

    def ask(path):
        if method == "GET":
            return get(site, path, tokens["eve"])
        return post(site, path, {"user": "eve", "role": "admin"}, tokens["eve"])

    hidden = check_page(ask(PEOPLE), 404)
    assert "no such repository" in words(hidden)
    for path in ("/ada/nothing/people", "/nobody/shop/people", "/ada/%00/people"):
        absent = ask(path)
        assert (absent.status, absent.body) == (hidden.status, hidden.body), path
    assert snapshot(pool) == before


# --- headers, static files and errors ------------------------------------------------


def test_static_files_are_ours_and_have_their_headers(site):
    page = "/login"
    links = Tree(check_page(get(site, page)).body).root.all("link")
    sheets = [
        urljoin(page, n.attrs["href"]) for n in links if "stylesheet" in n.attrs.get("rel", "")
    ]
    icons = [urljoin(page, n.attrs["href"]) for n in links if "icon" in n.attrs.get("rel", "")]
    assert sheets and icons, "a page links its style and an icon"
    used = []
    for sheet in sheets:
        reply = get(site, sheet)
        assert reply.headers["content-type"].startswith("text/css")
        css = re.sub(rb"/\*.*?\*/", b"", reply.body, flags=re.DOTALL)  # comments load nothing
        assert not re.search(rb"""@import\s+['"]?(https?:)?//""", css)
        assert not re.search(rb"""url\(\s*['"]?(https?:)?//""", css)
        for url in re.findall(rb"""url\(\s*['"]?([^'")]+)""", css):
            if not url.startswith(b"data:"):
                used.append(urljoin(sheet, url.decode()))
    fonts = [url for url in used if url.endswith(".woff2")]
    assert fonts, "the style uses our fonts"
    for url in [*sheets, *icons, *used]:
        assert url.startswith("/static/"), url
        reply = get(site, url)  # without a login
        assert reply.status == 200 and reply.body, url
        assert reply.headers["content-security-policy"] == CSP
        assert reply.headers["x-content-type-options"] == "nosniff"
        assert reply.headers["referrer-policy"] == "same-origin"
        assert reply.headers.get("cache-control") != "no-store"
    ours = Path(__file__).parents[1] / "src" / "forge" / "static" / "fonts"
    for url in fonts:
        assert get(site, url).body == (ours / url.rsplit("/", 1)[1]).read_bytes()


@pytest.mark.parametrize(
    "path",
    ["/static", "/static/", "/static/zqnothing.css", "/static/../web.py",
     "/static/%2e%2e/auth.py", "/static/..%2fauth.py", "/static/..%5cauth.py",
     "/static/%2e%2e%2f%2e%2e%2fpyproject.toml", "/static/C:%5cWindows%5cwin.ini",
     "/static/%00"],
)
def test_nothing_outside_the_static_folder_is_served(site, account, path):
    reply = check_page(get(site, path, account("ada")), 404)
    for hint in (b"import ", b"[project]", b"[fonts]"):
        assert hint not in reply.body


@pytest.mark.parametrize(
    "path",
    ["/zqnothing", "/favicon.ico", "/ada/shop/zqnothing", "/ada/shop/commits",
     "/ada/shop/people/x", "/a/b/c/d/e", "/%00/%00", f"/{quote('<zq>')}"],
)
def test_an_unknown_address_is_a_404_page(site, stage, path):
    reply = check_page(get(site, path, stage), 404)
    assert b"<zq" not in reply.body


@pytest.mark.parametrize(
    "method, path",
    [("PUT", "/login"), ("DELETE", "/login"), ("GET", "/logout"), ("GET", "/new/repo"),
     ("HEAD", "/new/repo"), ("PUT", "/new/repo"), ("POST", "/"),
     ("DELETE", "/"), ("DELETE", "/ada/shop"), ("POST", "/ada/shop"),
     ("POST", "/ada/shop/history"), ("PUT", PEOPLE),
     ("POST", "/static/style.css"), ("DELETE", "/static/zqnothing.css")],
)
def test_a_wrong_method_is_a_405_page_for_everybody(site, pool, stage, method, path):
    before = snapshot(pool)
    origin = {"Origin": f"http://127.0.0.1:{site.port}"}
    for headers in ({**cookie(stage), **origin}, origin, None):
        reply = check_page(site.request(method, path, headers=headers), 405)
        assert reply.headers["allow"] and method not in reply.headers["allow"].split(", ")
    assert snapshot(pool) == before


def padded(data, size):
    """A form of exactly `size` bytes."""
    start = urlencode(data).encode() + b"&pad="
    return start + b"z" * (size - len(start))


@pytest.mark.parametrize("path", POSTS)
def test_a_body_over_64_kib_is_413(site, pool, stage, path):
    token = None if path in ("/login", "/new/account") else stage
    before = snapshot(pool)
    for body in (padded(VALID[path], LIMIT + 1), iter([padded(VALID[path], LIMIT), b"z"])):
        reply = check_page(post(site, path, token=token, body=body), 413)
        assert "too large" in words(reply)
    assert snapshot(pool) == before


def test_a_body_of_exactly_64_kib_is_taken(site, stage):
    reply = post(site, "/new/repo", token=stage, body=padded({"name": "lib"}, LIMIT))
    assert_redirect(reply, "/ada/lib")


INSIDE = r"C:\Users\zqinside\data\repos\1\refs\heads\main.lock"


def fail_with(error):
    def fail(*args, **kwargs):
        raise error

    return fail


def assert_says_nothing(reply):
    for hint in (b"zqinside", b"C:\\", b".lock", b"Error(", b"psycopg", b"5434"):
        assert hint not in reply.body


@pytest.mark.parametrize("error", [psycopg.OperationalError, psycopg_pool.PoolTimeout])
@pytest.mark.parametrize(
    "method, path",
    [("GET", "/"), ("GET", "/ada/shop"), ("GET", PEOPLE), ("POST", "/login"),
     ("POST", "/new/account"), ("POST", "/logout"), ("POST", "/new/repo"), ("POST", PEOPLE)],
)
def test_an_unreachable_database_is_a_503_page(
    site, stage, monkeypatch, method, path, error
):
    monkeypatch.setattr(site.pool, "connection", fail_with(error(f"zq {INSIDE}")))
    if method == "GET":
        reply = get(site, path, stage)
    else:
        token = None if path in ("/login", "/new/account") else stage
        reply = post(site, path, VALID[path], token=token)
    check_page(reply, 503)
    assert "the database can't be reached: try again" in words(reply)
    assert_says_nothing(reply)


@pytest.mark.parametrize("error", [RuntimeError, OSError, psycopg.errors.CheckViolation])
def test_an_unexpected_fault_is_a_500_page(site, stage, pool, monkeypatch, error):
    monkeypatch.setattr(site.storage, "create", fail_with(error(f"zq {INSIDE}")))
    reply = check_page(post(site, "/new/repo", {"name": "lib"}, stage), 500)
    assert_says_nothing(reply)
    assert count(pool, "repos") == 1  # no row stays without its folder


# --- web_db ------------------------------------------------------------------------


def new_users(conn, password_hash, *names):
    from forge import db

    return [db.add_user(conn, name, password_hash).id for name in names]


def test_repos_of_lists_own_first_then_by_owner_and_name(conn, password_hash):
    from forge import db, web_db

    mia, abe, zed = new_users(conn, password_hash, "mia", "abe", "zed")

    def repo(owner, name):
        return db.add_repo(conn, owner, name).id

    db.set_role(conn, repo(zed, "kite"), mia, "read")
    repo(mia, "zeta")
    db.set_role(conn, repo(abe, "lamp"), mia, "write")
    db.set_role(conn, repo(abe, "drum"), mia, "admin")
    own = repo(mia, "apple")
    db.set_role(conn, own, abe, "read")  # others' roles must not double a row
    db.set_role(conn, own, zed, "write")
    db.set_role(conn, repo(abe, "secret"), zed, "admin")

    assert [tuple(row) for row in web_db.repos_of(conn, mia)] == [
        ("mia", "apple", "admin"),
        ("mia", "zeta", "admin"),
        ("abe", "drum", "admin"),
        ("abe", "lamp", "write"),
        ("zed", "kite", "read"),
    ]


def test_repos_of_somebody_with_nothing_is_empty(conn, password_hash):
    from forge import db, web_db

    ada, bob = new_users(conn, password_hash, "ada", "bob")
    db.add_repo(conn, ada, "shop")
    assert list(web_db.repos_of(conn, bob)) == []


def test_people_of_lists_collaborators_by_name_without_the_owner(conn, password_hash):
    from forge import db, web_db

    ada, zed, bob, mia, eve = new_users(conn, password_hash, "ada", "zed", "bob", "mia", "eve")
    shop, other = db.add_repo(conn, ada, "shop").id, db.add_repo(conn, ada, "lib").id
    for user, role in [(zed, "read"), (bob, "admin"), (mia, "write")]:
        db.set_role(conn, shop, user, role)
    db.set_role(conn, other, eve, "read")

    assert [tuple(row) for row in web_db.people_of(conn, shop)] == [
        ("bob", "admin"),
        ("mia", "write"),
        ("zed", "read"),
    ]
    assert list(web_db.people_of(conn, db.add_repo(conn, ada, "bare").id)) == []


def test_web_db_never_commits(conn, pool, password_hash):
    from forge import db, web_db

    ada, bob = new_users(conn, password_hash, "ada", "bob")
    shop = db.add_repo(conn, ada, "shop").id
    db.set_role(conn, shop, bob, "read")
    web_db.repos_of(conn, ada)
    web_db.people_of(conn, shop)
    conn.rollback()
    assert count(pool, "users") == 0
