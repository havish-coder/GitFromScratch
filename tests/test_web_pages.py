"""M6 pages: files, one file, history and one commit (m6-web.md, sections 1 and 2).

Pages are checked by meaning (status, headers, links that are followed, words), never by their
exact HTML. Repos are filled by writing objects and refs into the bare repo with tgit's own
functions; web_read has its own tests against real Git.

A server costs time, so each test makes one and checks many things on it.
"""

import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit

import pytest

from conftest import run_git

pytest_plugins = ["forge_fixtures"]

CSP = (
    "default-src 'none'; style-src 'self'; font-src 'self'; img-src 'self'; "
    "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source",
        "track", "wbr"}
URL_ATTRS = ("href", "src", "action", "formaction", "srcset", "data", "poster", "background")

SHOP = "/ada/shop"
# The instant the pages must show as SHOWN. It is stored with another offset, so a page that
# shows the writer's local time (17:30) is wrong.
NOON = int(datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc).timestamp())
SHOWN = "24 Dec 2026, 12:00"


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
        if self.tag in ("script", "style"):
            return ""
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


def tree(reply):
    return Tree(reply.body).root


def words(reply):
    return " ".join(tree(reply).text().split())


def data_of(reply):
    """Every piece of text of the page, as it stands there (spaces and tabs kept)."""
    return [c for node in tree(reply).walk() for c in node.children if isinstance(c, str)]


def check_page(reply, status=200):
    """What holds for every page, whatever it shows (and whatever a repo put into it)."""
    allowed = status if isinstance(status, tuple) else (status,)
    assert reply.status in allowed, (reply.status, reply.body[:600])
    assert reply.headers["content-type"].lower().startswith("text/html")
    assert reply.headers["content-security-policy"] == CSP
    assert reply.headers["x-content-type-options"] == "nosniff"
    assert reply.headers["referrer-policy"] == "same-origin"
    assert reply.headers["cache-control"] == "no-store"
    lower = reply.body.lower()
    assert b"<script" not in lower and b"<style" not in lower and b"traceback" not in lower
    control = re.search(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", reply.body)
    assert not control, f"a raw control character: {reply.body[control.start() - 60:][:120]!r}"
    for node in tree(reply).walk():
        assert node.tag not in ("script", "style", "iframe", "object", "embed", "base", "zq")
        assert "style" not in node.attrs, f"inline style on <{node.tag}>"
        bad = [name for name in node.attrs if name.startswith("on") or "zq" in name]
        assert not bad, f"<{node.tag}> has {bad}"
        if node.tag == "img":
            assert node.attrs.get("src", "").startswith("/static/"), node.attrs
        for name in URL_ATTRS:
            # The one way out: a link to a deployed app (m8.md, section 7). Nothing is loaded.
            if (node.tag, name) == ("a", "href") and re.fullmatch(
                    r"http://127\.0\.0\.2:80\d\d/", node.attrs.get(name, "")):
                assert node.attrs.get("rel") == "noreferrer"
                continue
            url = urlsplit(node.attrs.get(name, "").strip())
            assert (url.scheme, url.netloc) == ("", ""), f"{name}={node.attrs[name]!r}"
    return reply


# --- asking and following ---------------------------------------------------------


def ask(site, path, token=None, headers=None):
    headers = dict(headers or {})
    if token:
        headers["Cookie"] = f"tinyforge={token}"
    return site.request("GET", path, headers=headers)


def see(site, path, token, status=200):
    return check_page(ask(site, path, token), status)


def address(page, href):
    """What a browser asks for when `href` is followed on `page`."""
    href = re.sub(r"[\t\r\n]", "", href.strip())
    url = urlsplit(quote(urljoin(page, href), safe="!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"))
    return url.path + ("?" + url.query if url.query else "")


def links(reply, page):
    """[(node, address)] of every link to this server, in the order of the page."""
    found = []
    for node in tree(reply).all("a"):
        if "href" in node.attrs:
            found.append((node, address(page, node.attrs["href"])))
    return found


def to(url):
    return urlsplit(url).path


def query(url):
    return parse_qs(urlsplit(url).query, keep_blank_values=True)


def commit_url(oid, repo=SHOP):
    return f"{repo}/commits/{oid}"


def commit_links(reply, page, repo=SHOP):
    """The commits a page links to, each once, in the order of the page."""
    found = []
    for _, url in links(reply, page):
        path = to(url)
        if path.startswith(f"{repo}/commits/") and path.rsplit("/", 1)[1] not in found:
            found.append(path.rsplit("/", 1)[1])
    return found


def plain(text):
    """A right-to-left mark may be shown as it is or written out: the contract doesn't say."""
    return text.replace("\\u202e", "\u202e")


def shown(name):
    """A name from a repo as the contract's filter shows it."""
    text = name.decode("utf-8", "backslashreplace")
    return "".join(f"\\x{ord(c):02x}" if (c < " " and c != "\t") or c == "\x7f" else c
                   for c in text)


def entry_link(reply, page, name, repo=SHOP):
    """(node, address) of the link that is called `name` and leads into the files."""
    wanted = shown(name).strip()
    found = [(n, u) for n, u in links(reply, page) if to(u) == repo and "path" in query(u)]
    exact = [pair for pair in found if plain("".join(_pieces(pair[0]))).strip() == wanted]
    close = exact or [pair for pair in found if wanted in plain("".join(_pieces(pair[0])))]
    assert close, f"no link to a file or folder called {wanted!r} on {page}"
    return close[0]


def _pieces(node):
    for child in node.children:
        if isinstance(child, Node):
            yield from _pieces(child)
        else:
            yield child


def row_of_link(reply, page, url, others):
    """The largest element around the first link to `url` that holds no link `others` picks."""
    found = links(reply, page)
    foreign = {node for node, u in found if others(u)}
    node = next(node for node, u in found if u == url)
    while node.parent is not None and not foreign.intersection(node.parent.all("a")):
        node = node.parent
    return node


def row_of_text(reply, wanted, others):
    """The words around the text `wanted`: its largest element that holds none of `others`."""
    for node in tree(reply).walk():
        if node.tag != "title" and any(isinstance(c, str) and wanted in c for c in node.children):
            while node.parent and not any(o in node.parent.text() for o in others):
                node = node.parent
            return node.text()
    raise AssertionError(f"{wanted!r} isn't on the page")


def choose_branch(site, token, reply, page, name):
    """Pick `name` in the page's branch chooser (a GET form with `at`, or a link)."""
    for form in tree(reply).all("form"):
        if form.attrs.get("method", "get").lower() != "get":
            continue
        fields = [n for n in form.walk() if n.tag in ("input", "select", "button")
                  and n.attrs.get("name")]
        choosers = [n for n in fields if n.attrs["name"] == "at"]
        offered = [o.attrs.get("value", o.text().strip())
                   for n in choosers if n.tag == "select" for o in n.all("option")]
        offered += [n.attrs.get("value", "") for n in choosers if n.tag != "select"]
        if name not in offered:
            continue
        sent = [(n.attrs["name"], n.attrs.get("value", "")) for n in fields
                if n.tag == "input" and n.attrs.get("type") == "hidden" and n.attrs["name"] != "at"]
        action = urlsplit(address(page, form.attrs.get("action") or page)).path
        url = action + "?" + urlencode([*sent, ("at", name)])
        return url, see(site, url, token)
    for _, url in links(reply, page):
        if query(url).get("at") == [name]:
            return url, see(site, url, token)
    raise AssertionError(f"the page offers no way to choose the branch {name!r}")


# --- filling a repo ---------------------------------------------------------------


def new_repo(site, token, name="shop"):
    """The folder of a new repo of the person whose token this is."""
    from forge import db

    made = site.request("POST", "/api/repos", json={"name": name}, token=token)
    assert made.status == 201, made.body
    with site.pool.connection() as conn:
        return site.storage.folder(db.find_repo(conn, "ada", name).id)


def put_tree(repo, files):
    """Store {path: content} (bytes) as blobs and trees; the root's name."""
    from tgit import objects

    here, below = [], {}
    for path, content in files.items():
        name, slash, rest = path.partition(b"/")
        if slash:
            below.setdefault(name, {})[rest] = content
        else:
            oid = objects.write_object(repo, "blob", content)
            here.append((objects.FILE_MODE, name, oid))
    here += [(objects.FOLDER_MODE, name, put_tree(repo, inner)) for name, inner in below.items()]
    return objects.write_object(repo, "tree", objects.tree_content(here))


def commit(repo, files, *parents, message=b"zqmessage", author=b"Grace Zq <grace@example.com>",
           when=NOON, offset=b"+0530", stored=None):
    """`when` is the author's time. The committer's is the same, or `stored`."""
    from tgit import objects

    who = b"%s %d %s" % (author, when, offset)
    whose = b"%s %d %s" % (author, when if stored is None else stored, offset)
    lines = [b"tree " + put_tree(repo, files).encode()]
    lines += [b"parent " + parent.encode() for parent in parents]
    lines += [b"author " + who, b"committer " + whose, b"", message, b""]
    return objects.write_object(repo, "commit", b"\n".join(lines))


def branch(repo, name, oid):
    from tgit import refs

    refs.set_branch(repo, name, oid)


README = b"# zqheading\n**zqstars** <img src=x onerror=1> &amp;\n"
CODE_1 = b"zqkeep\nzqold\nzqtail\n"
CODE_2 = b"zqkeep\nzqfresh\nzqmore\nzqtail\n"
SECOND = (b"zqsecond change code\n\nzqbody first paragraph\nzqbody same paragraph\n\n"
          b"zqbody last paragraph")


def story(repo):
    """main:  c1 - c2 - c3 - m       (m merges feature/topic into c3)
                     \\_____ f /       old -> c1,  side -> s (on top of c2, not merged)"""
    one = {
        b"README.md": README,
        b"zqtop.txt": b"zqtopfirst\n",
        b"nonl.txt": b"zqnonewline",
        b"dos.txt": b"zqdos\r\n",
        b"src/zqsrc.txt": b"zqinsrc\n",
        b"src/pkg/zqpkg.txt": b"zqinpkg\n",
        b"src/pkg/code.py": CODE_1,
    }
    two = {**one, b"src/pkg/code.py": CODE_2, b"zqnotes.txt": b"zqnote\n"}
    three = {**two, b"zqtop.txt": b"zqtopsecond\n"}
    topic = {**two, b"zqtopic.txt": b"zqintopic\n"}
    c = {}
    c["c1"] = commit(repo, one, message=b"zqfirst add everything", when=NOON - 300)
    c["c2"] = commit(repo, two, c["c1"], message=SECOND)
    c["c3"] = commit(repo, three, c["c2"], message=b"zqthird change top", when=NOON + 100)
    c["f"] = commit(repo, topic, c["c2"], message=b"zqfeature work", when=NOON + 200)
    c["m"] = commit(repo, {**three, b"zqtopic.txt": b"zqintopic\n"}, c["c3"], c["f"],
                    message=b"zqmerge the topic", when=NOON + 300)
    c["s"] = commit(repo, {**two, b"zqside.txt": b"zqonside\n"}, c["c2"],
                    message=b"zqunmerged idea", when=NOON + 400)
    for name, label in [("main", "m"), ("feature/topic", "f"), ("old", "c1"), ("side", "s")]:
        branch(repo, name, c[label])
    return c


SUBJECTS = {"c1": "zqfirst add everything", "c2": "zqsecond change code",
            "c3": "zqthird change top", "f": "zqfeature work", "m": "zqmerge the topic",
            "s": "zqunmerged idea"}


@pytest.fixture
def stage(site, account):
    """(token of ada, commits): ada/shop holds the story."""
    token = account("ada")
    repo = new_repo(site, token)
    return token, story(repo)


# --- files ------------------------------------------------------------------------


TOP = (b"src", b"README.md", b"dos.txt", b"nonl.txt", b"zqnotes.txt", b"zqtop.txt",
       b"zqtopic.txt")


def check_last_commits(reply, page, commits, expected):
    """Each entry's row links to the commit that last changed it and has its subject."""
    entries = {name: entry_link(reply, page, name)[1] for name in expected}
    for name, label in expected.items():
        row = row_of_link(reply, page, entries[name],
                          lambda u: u in entries.values() and u != entries[name])
        text = " ".join(row.text().split())
        assert SUBJECTS[label] in text, (name, text)
        for other, subject in SUBJECTS.items():
            assert other == label or subject not in text, (name, text)
        hrefs = [to(address(page, a.attrs.get("href", ""))) for a in row.all("a")]
        assert commit_url(commits[label]) in hrefs, (name, hrefs)


def test_folders_list_their_entries_with_the_last_commit_and_lead_to_each_other(site, stage):
    token, c = stage
    top = see(site, SHOP, token)

    # folders first, then files, each in byte order
    at = [next(i for i, (_, u) in enumerate(links(top, SHOP))
               if u == entry_link(top, SHOP, name)[1]) for name in TOP]
    assert at == sorted(at), "not in order"
    check_last_commits(top, SHOP, c, {b"src": "c2", b"README.md": "c1", b"zqtop.txt": "c3",
                                      b"zqnotes.txt": "c2", b"zqtopic.txt": "f"})
    assert "zqsrc.txt" not in words(top) and "zqside.txt" not in words(top)

    _, src_url = entry_link(top, SHOP, b"src")
    src = see(site, src_url, token)
    assert "zqsrc.txt" in words(src) and "zqtop.txt" not in words(src)
    _, pkg_url = entry_link(src, src_url, b"pkg")
    pkg = see(site, pkg_url, token)
    assert "zqpkg.txt" in words(pkg) and "zqsrc.txt" not in words(pkg)
    check_last_commits(pkg, pkg_url, c, {b"code.py": "c2", b"zqpkg.txt": "c1"})

    for marker in ("zqsrc.txt", "zqtop.txt"):  # the way back up: the parent and the top
        assert any(marker in words(see(site, u, token))
                   for _, u in links(pkg, pkg_url) if to(u) == SHOP), f"no way up to {marker}"

    _, code_url = entry_link(pkg, pkg_url, b"code.py")
    assert "zqfresh" in words(see(site, code_url, token))


def test_the_readme_is_plain_text_and_the_clone_command_uses_the_browsers_address(site, stage):
    token, _ = stage
    top = see(site, SHOP, token)
    text = "".join(data_of(top))
    for line in README.decode().splitlines():
        assert line in text, "the README isn't shown as it is written"
    assert f"tgit clone http://127.0.0.1:{site.port}{SHOP}" in words(top)
    other = check_page(ask(site, SHOP, token, {"Host": "forge.test:81"}))
    assert "tgit clone http://forge.test:81/ada/shop" in words(other)
    hostile = ask(site, SHOP, token, {"Host": 'x"><zq onzq=1>'})
    check_page(hostile, (200, 400, 404))


@pytest.mark.parametrize("chosen", ["feature/topic", "a full hash"])
def test_another_branch_or_a_commit_stays_chosen_through_the_links(site, stage, chosen):
    token, c = stage
    top = see(site, SHOP, token)
    if chosen == "feature/topic":
        url, page = choose_branch(site, token, top, SHOP, chosen)
    else:
        chosen = c["f"]
        url = f"{SHOP}?at={chosen}"
        page = see(site, url, token)
    assert "zqtopic.txt" in words(page) and SUBJECTS["m"] not in words(page)
    check_last_commits(page, url, c, {b"src": "c2", b"zqtopic.txt": "f", b"zqtop.txt": "c1"})

    def into_files(reply, here):
        found = [u for _, u in links(reply, here) if to(u) == SHOP and "path" in query(u)]
        for target in found:
            assert query(target).get("at") == [chosen], f"{target} on {here} loses the branch"

    into_files(page, url)
    _, src_url = entry_link(page, url, b"src")
    src = see(site, src_url, token)
    into_files(src, src_url)
    _, pkg_url = entry_link(src, src_url, b"pkg")
    pkg = see(site, pkg_url, token)
    into_files(pkg, pkg_url)
    _, code_url = entry_link(pkg, pkg_url, b"code.py")
    into_files(see(site, code_url, token), code_url)
    up = [see(site, u, token) for _, u in links(src, src_url)
          if to(u) == SHOP and query(u).get("at") == [chosen]]
    assert any("zqtopic.txt" in words(reply) for reply in up), "no way up on the chosen branch"

    old_url, old = choose_branch(site, token, top, SHOP, "old")
    assert "zqtop.txt" in words(old) and "zqnotes.txt" not in words(old), old_url


def test_an_empty_repo_explains_how_to_push(site, account):
    token = account("ada")
    new_repo(site, token, "empty")
    reply = check_page(ask(site, "/ada/empty", token, {"Host": "forge.test:81"}))
    assert "push" in words(reply) and "http://forge.test:81/ada/empty" in words(reply)
    see(site, "/ada/empty/history", token, (200, 404))
    see(site, "/ada/empty/history?all=1", token, (200, 404))
    see(site, "/ada/empty?path=a", token, (200, 404))
    see(site, "/ada/empty?at=main", token, (200, 404))


def test_a_bad_path_at_or_hash_is_404(site, stage):
    token, c = stage
    for path in ["../..", "..", ".", "/", "/etc", "a//b", "src/", "/src", "src//pkg", "src/..",
                 "src/./pkg", "zqnothing", "README.md/x", "zqtop.txt/", "src\\pkg"]:
        see(site, f"{SHOP}?{urlencode({'path': path})}", token, 404)
    for raw in ["%00", "src%00", "%", "%zz", "%2", "%ff%fe", "%2e%2e%2f%2e%2e", "%252e%252e",
                "a" * 5000]:
        see(site, f"{SHOP}?path={raw}", token, 404)
    orphan = commit(site.storage.folder(_repo_id(site)), {b"x": b"x\n"}, message=b"zqorphan")
    bad = ["zqnothing", "HEAD", "feature", c["m"][:7], c["m"][:39], c["m"] + "0", "0" * 40,
           orphan, "../..", "..%2f..%2fHEAD", "%00", "%", '"><zq onzq=1>']
    for at in bad:
        value = at if "%" in at else quote(at, safe="")
        for page in (SHOP, f"{SHOP}/history"):
            see(site, f"{page}?at={value}", token, 404)
    tree_oid = _tree_of(site, c["m"])
    for oid in ["main", "old", c["m"][:7], c["m"][:39], c["m"] + "0", "0" * 40, orphan,
                tree_oid, "g" * 40, "%00", "%2e%2e", quote("<zq>", safe="")]:
        see(site, commit_url(oid), token, 404)
    see(site, f"{SHOP}?path=", token)


def _repo_id(site):
    from forge import db

    with site.pool.connection() as conn:
        return db.find_repo(conn, "ada", "shop").id


def _tree_of(site, oid):
    from tgit import objects

    return objects.read_object(site.storage.folder(_repo_id(site)), oid)[1][5:45].decode()


# --- one file -----------------------------------------------------------------------


def test_one_file_shows_numbered_lines_and_notes(site, account, monkeypatch):
    token = account("ada")
    repo = new_repo(site, token)
    lines = [b"zqone", b"    zqindented", b"zqtab_a\tzqtab_b", b"<zq onzq=1><b>zqbold</b> &amp;",
             b'</pre></textarea><script>alert(1)</script> {{7*7}}', b"zqesc\x1b[31m\x07",
             b"zqlatin\xff", b"", b"zqlast"]
    files = {
        b"plain.txt": b"\n".join(lines) + b"\n",
        b"empty.txt": b"",
        b"blob.bin": b"zqhidden\x00\x01\x02\n",
        b"big.txt": b"zqbigline\n" * 40,
        b"crlf.txt": b"zqcr_one\r\nzqcr_two\r\n",
        b"nonl.txt": b"zqfirstline\nzqnofinal",
    }
    branch(repo, "main", commit(repo, files))

    def view(name):
        return see(site, f"{SHOP}?path={name}", token)

    plain = view("plain.txt")
    data = data_of(plain)
    for line in lines:
        if line:
            assert any(shown(line) in piece for piece in data), shown(line)
    for number, name in [(1, "zqone"), (2, "zqindented"), (9, "zqlast")]:
        others = [o for o in ("zqone", "zqindented", "zqtab_a", "zqlast") if o != name]
        row = row_of_text(plain, name, others + ["zqbold", "zqlatin"])
        assert re.findall(r"\d+", row) == [str(number)], (name, row)
    assert not tree(plain).all("b")

    view("empty.txt")
    binary = view("blob.bin")
    assert "binary" in words(binary).lower() and b"zqhidden" not in binary.body

    assert "zqbigline" in words(view("big.txt"))
    from forge import web_read

    monkeypatch.setattr(web_read, "MAX_FILE", 100)  # read at call time
    big = view("big.txt")
    assert "large" in words(big).lower() and b"zqbigline" not in big.body
    monkeypatch.undo()

    crlf = view("crlf.txt")
    assert "zqcr_one" in words(crlf) and "zqcr_two" in words(crlf)
    for bad in (b"zqcr_one\r", b"zqcr_one\\x0d", b"zqcr_one\\r", b"zqcr_one&#13;"):
        assert bad not in crlf.body
    nonl = view("nonl.txt")
    assert "zqnofinal" in words(nonl)
    assert re.findall(r"\d+", row_of_text(nonl, "zqnofinal", ["zqfirstline"])) == ["2"]


# --- history --------------------------------------------------------------------------


def test_history_shows_the_commits_in_order_with_their_words_and_branches(site, stage):
    token, c = stage
    page = f"{SHOP}/history"
    reply = see(site, page, token)
    order = commit_links(reply, page)
    assert sorted(order) == sorted(c[k] for k in ("m", "f", "c3", "c2", "c1"))
    assert order[0] == c["m"] and order[-2:] == [c["c2"], c["c1"]]  # children before parents

    def row(label):
        url = commit_url(c[label])
        node = row_of_link(reply, page, url, lambda u: "/commits/" in u and u != url)
        return " ".join(node.text().split())

    times = {"m": "24 Dec 2026, 12:05", "c3": "24 Dec 2026, 12:01", "c2": SHOWN,
             "c1": "24 Dec 2026, 11:55"}
    for label in ("m", "f", "c3", "c2", "c1"):
        text = row(label)
        assert SUBJECTS[label] in text and "Grace Zq" in text, (label, text)
        assert label not in times or times[label] in text, (label, text)
        assert "zqbody" not in text, "only the subject"
    beside = {"m": "main", "f": "feature/topic", "c1": "old"}
    for label in ("m", "f", "c3", "c2", "c1"):
        for owner, name in beside.items():
            found = re.search(rf"(?<![\w/]){name}(?![\w/])", row(label)) is not None
            assert found == (label == owner), (label, name, row(label))
    assert SUBJECTS["s"] not in words(reply)

    drawings = tree(reply).all("svg")
    assert drawings, "the lines are drawn as SVG"
    for svg in drawings:
        hidden = any(n.attrs.get("aria-hidden") == "true" for n in _up(svg))
        named = svg.attrs.get("aria-label") or svg.attrs.get("aria-labelledby") or svg.all("title")
        assert hidden or named, f"an SVG without a text alternative: {svg.attrs}"

    everything = see(site, page + "?all=1", token)
    assert set(commit_links(everything, page)) == set(c.values())
    side = see(site, page + "?at=side", token)
    assert commit_links(side, page) == [c["s"], c["c2"], c["c1"]]
    topic = see(site, page + "?at=feature%2Ftopic", token)
    assert commit_links(topic, page) == [c["f"], c["c2"], c["c1"]]
    _, chosen = choose_branch(site, token, reply, page, "side")
    assert c["s"] in commit_links(chosen, page) and c["m"] not in commit_links(chosen, page)
    pinned = see(site, f"{page}?at={c['c2']}", token)
    assert commit_links(pinned, page) == [c["c2"], c["c1"]]


def _up(node):
    while node is not None:
        yield node
        node = node.parent


def test_history_comes_in_pages_of_50_and_a_bad_skip_is_no_fault(site, account):
    token = account("ada")
    repo = new_repo(site, token)
    made = []
    for n in range(101):
        made.append(commit(repo, {b"n": b"same\n"}, *made[-1:], message=b"zqc %d" % n,
                           when=NOON + n))
    branch(repo, "trunk", made[-1])
    branch(repo, "main", made[-1])
    newest = made[::-1]
    page = f"{SHOP}/history?at=trunk"
    seen = []
    for size in (50, 50, 1):
        reply = see(site, page, token)
        found = commit_links(reply, page)
        assert found == newest[len(seen):len(seen) + size], page
        seen += found
        older = [u for _, u in links(reply, page)
                 if to(u) == f"{SHOP}/history" and query(u).get("skip") == [str(len(seen))]]
        if len(seen) < len(newest):
            assert older, f"no link to the older commits after {len(seen)}"
            assert query(older[0]).get("at") == ["trunk"], "the older page loses the branch"
            page = older[0]
        else:
            assert not older, "a link to older commits after the last one"
    assert seen == newest
    at_end = see(site, f"{SHOP}/history?skip=101", token, (200, 404))
    assert commit_links(at_end, f"{SHOP}/history") == []

    for skip in ["-1", "-50", "-" + "9" * 30, "9" * 30, "9" * 5000, "abc", "", "1e3", "0x10",
                 "1.5", "+5", "%205", "%00", "%ff", "%", "%D9%A3", "%C2%B2"]:
        see(site, f"{SHOP}/history?skip={skip}", token, (200, 404))


# --- one commit -------------------------------------------------------------------------


def check_diff_rows(reply, expected):
    """expected: {line: (numbers, mark)}; mark is "+", "-" or "" for a line that stays."""
    for line, (numbers, mark) in expected.items():
        row = row_of_text(reply, line, [other for other in expected if other != line])
        rest = row.replace(line, " ").replace("\u2212", "-")
        assert re.findall(r"\d+", rest) == numbers, (line, row)
        for sign in "+-":
            assert (sign in rest) == (sign == mark), (line, row)


def counted(text, count, sign, word):
    signs = r"\+" if sign == "+" else "[-\u2212]"
    return re.search(rf"{signs}\s*{count}\b|\b{count}\s+(lines?\s+)?{word}|{word}:?\s+{count}\b",
                     text)


def test_one_commit_shows_message_author_parents_files_and_rows(site, stage):
    token, c = stage
    url = commit_url(c["c2"])
    reply = see(site, url, token)
    text = words(reply)
    for line in SECOND.decode().split("\n"):
        assert line in text, line
    assert "\\x0a" not in text, "the lines of a message are shown as lines"
    assert "Grace Zq" in text and SHOWN in text and c["c2"][:7] in text
    assert commit_url(c["c1"]) in [to(u) for _, u in links(reply, url)]
    assert re.search(r"\b2\s+files\b|files( changed)?:?\s+2\b", text)
    assert "src/pkg/code.py" in text and "zqnotes.txt" in text and "zqtop.txt" not in text
    head = row_of_text(reply, "src/pkg/code.py", ["zqnotes.txt", "zqbody", "zqkeep"])
    assert counted(head, 2, "+", "added") and counted(head, 1, "-", "removed"), head
    assert "@@" in text
    check_diff_rows(reply, {
        "zqkeep": (["1", "1"], ""),
        "zqold": (["2"], "-"),
        "zqfresh": (["2"], "+"),
        "zqmore": (["3"], "+"),
        "zqtail": (["3", "4"], ""),
    })

    # the first commit: everything is added, and there is no parent
    url = commit_url(c["c1"])
    first = see(site, url, token)
    text = words(first)
    for name in ("README.md", "zqtop.txt", "src/zqsrc.txt", "src/pkg/code.py", "dos.txt"):
        assert name in text, name
    assert commit_links(first, url) in ([], [c["c1"]])
    assert "No newline at end of file" in text
    assert b"zqdos\r" not in first.body and b"zqdos\\x0d" not in first.body
    assert b"zqdos\\r" not in first.body

    # a merge is compared with its first parent: only what the other side brought
    url = commit_url(c["m"])
    merge = see(site, url, token)
    text = words(merge)
    assert "zqtopic.txt" in text and "zqintopic" in text
    assert "zqtop.txt" not in text and "code.py" not in text
    parents = [to(u) for _, u in links(merge, url)]
    assert commit_url(c["c3"]) in parents and commit_url(c["f"]) in parents
    assert parents.index(commit_url(c["c3"])) < parents.index(commit_url(c["f"]))


def test_binary_and_too_large_files_have_a_note_and_no_rows(site, account, monkeypatch):
    from forge import web_read

    token = account("ada")
    repo = new_repo(site, token)
    one = commit(repo, {b"a.bin": b"zqhidden\x00one", b"big.txt": b"zqbigline\n" * 40,
                        b"ok.txt": b"zqfine\n"})
    two = commit(repo, {b"a.bin": b"zqhidden\x00two", b"big.txt": b"zqbigline\n" * 41,
                        b"ok.txt": b"zqbetter\n"}, one)
    branch(repo, "main", two)
    monkeypatch.setattr(web_read, "MAX_FILE", 100)
    for oid, line in [(one, "zqfine"), (two, "zqbetter")]:
        reply = see(site, commit_url(oid), token)
        text = words(reply)
        assert "a.bin" in text and "big.txt" in text and line in text
        assert "binary" in text.lower() and "large" in text.lower()
        assert b"zqhidden" not in reply.body and b"zqbigline" not in reply.body


# --- who may see --------------------------------------------------------------------------


def test_every_role_sees_the_pages_and_nobody_else(site, account, stage):
    from forge import db

    ada, c = stage
    tokens = {name: account(name) for name in ("bob", "cy", "dee", "eve")}
    with site.pool.connection() as conn:
        for name, role in [("bob", "read"), ("cy", "write"), ("dee", "admin")]:
            db.set_role(conn, _repo_id(site), db.find_user(conn, name)[0].id, role)
    tokens["ada"] = ada
    pages = {
        SHOP: "zqtop.txt",
        f"{SHOP}?at=feature%2Ftopic&path=src%2Fpkg": "zqpkg.txt",
        f"{SHOP}?path=src/pkg/code.py": "zqfresh",
        f"{SHOP}/history": SUBJECTS["m"],
        f"{SHOP}/history?all=1&skip=0": SUBJECTS["s"],
        commit_url(c["c2"]): "zqfresh",
    }
    for name, admin in [("ada", True), ("dee", True), ("cy", False), ("bob", False)]:
        for page, content in pages.items():
            reply = see(site, page, tokens[name])
            assert content in words(reply), (name, page)
            tabs = [u for _, u in links(reply, page) if to(u) == f"{SHOP}/people"]
            assert bool(tabs) == admin, (name, page, "people tab")
    for page in pages:
        hidden = see(site, page, tokens["eve"], 404)
        assert "no such repository" in words(hidden)
        absent = see(site, page.replace("/ada/shop", "/ada/nothing"), tokens["eve"], 404)
        assert absent.body == hidden.body, page
        for token in (None, "junk"):
            reply = ask(site, page, token)
            assert reply.status == 303, (page, reply.status)
            url = urlsplit(reply.headers["location"])
            assert (url.scheme, url.netloc, url.path) == ("", "", "/login")
            assert parse_qs(url.query).get("next") == [page]


# --- hostile content ------------------------------------------------------------------------

SCRIPT = b"<script>alert(1)<", b"script>"  # a folder and a file: together the whole tag
NAMES = [
    b'"><img src=x onzq=1>',
    b"' onmouseover=alert(1) zq='",
    b"x onzq=1 zq=2",
    b"{{7*7}}",
    b"{% include 'x' %}",
    b"ctl\x1b\x07\x01.txt",
    b"new\nline.txt",
    b"rtl\xe2\x80\xaegpj.exe",
    b"caf\xe9.txt",
    b"%2e%2e",
    b"%00",
    b"%zz%",
    b"a b+c&d=e?f#g;h",
    b"L" * 250,
    b"back\\slash",
    b"&amp;&lt;zq&gt;",
    b"javascript:alert(1)",
]
FOLDERS = [b"dir\xff\xfe", b'"><zq onzq=1>', b"f ?#&%2F+", b"{{8*8}}"]


def test_hostile_file_and_folder_names_are_only_text_and_their_links_work(site, account):
    token = account("ada")
    repo = new_repo(site, token)
    files = {name: b"zqbody%03d\n" % n for n, name in enumerate(NAMES)}
    files[b"/".join(SCRIPT)] = b"zqinscript\n"
    for n, folder in enumerate(FOLDERS):
        files[folder + b"/in\xc3<zq>"] = b"zqinfolder%03d\n" % n
    one = commit(repo, files)
    two = commit(repo, {path: content + b"zqmore\n" for path, content in files.items()}, one)
    branch(repo, "main", two)

    top = see(site, SHOP, token)
    for n, name in enumerate(NAMES):
        _, url = entry_link(top, SHOP, name)
        assert f"zqbody{n:03d}" in words(see(site, url, token)), name
    for folder, inner, marker in [(SCRIPT[0], SCRIPT[1], "zqinscript")] + [
        (folder, b"in\xc3<zq>", f"zqinfolder{n:03d}") for n, folder in enumerate(FOLDERS)
    ]:
        _, url = entry_link(top, SHOP, folder)
        inside = see(site, url, token)
        _, file_url = entry_link(inside, url, inner)
        file_page = see(site, file_url, token)
        assert marker in words(file_page), folder
        for _, up in links(file_page, file_url):  # breadcrumbs carry the hostile name
            if to(up) == SHOP:
                see(site, up, token)

    for oid in (one, two):  # the same names in the diff's headers
        text = plain("".join(data_of(see(site, commit_url(oid), token))))
        for name in NAMES:
            assert shown(name) in text, name
        assert "<script>alert(1)</script>" in text
    see(site, f"{SHOP}/history", token)


BRANCHES = ["'onmouseover=alert(1)", "{{7+7}}", "{%raw%}", "%2e%2e", "a&amp;b#c=d+e;f%00",
            "rtl\u202egpj", "caf\u00e9/deep/er", "x" * 80]
# All UTF-8: a push refuses a commit that isn't.
MESSAGE = (b"<script>alert(1)</script> \"><img src=x> ' onmouseover=zq {{7*7}} \x1b\xe2\x80\xae\n\n"
           b"</title></pre></textarea><zq onzq=1>\n%2e%2e {% raw %} \x07")
AUTHOR = (b"Eve\" onzq='1' {{7*7}} \x1b\xe2\x80\xae "
          b"<\"onzq=1 {{7*7}}@zq.example>")


def test_hostile_branches_messages_and_authors_are_only_text_and_every_link_works(site, account):
    token = account("ada")
    repo = new_repo(site, token)
    files = {b"f.txt": b"<zq onzq=1>\n", b"d/g.txt": b"zqg\n"}
    one = commit(repo, files, message=MESSAGE, author=AUTHOR)
    two = commit(repo, {**files, b"f.txt": b'"><img src=x>\n'}, one, message=MESSAGE, author=AUTHOR)
    branch(repo, "main", two)
    for name in BRANCHES:
        branch(repo, name, one if name.startswith("x") else two)

    top = see(site, SHOP, token)
    for name in BRANCHES:
        url, page = choose_branch(site, token, top, SHOP, name)
        _, folder = entry_link(page, url, b"d")
        assert "g.txt" in words(see(site, folder, token)), name
        history = f"{SHOP}/history?at={quote(name, safe='')}"
        assert one in commit_links(see(site, history, token), history), name

    for start in (f"{SHOP}/history", commit_url(two), commit_url(one)):
        text = words(see(site, start, token))
        for piece in ("<script>alert(1)</script>", '"><img src=x>', "{{7*7}}", "\\x1b"):
            assert piece in text, (start, piece)
        assert 'Eve" onzq=\'1\' {{7*7}}' in text, start

    # every link of the repo's pages, and every link those pages hold
    waiting, done = [SHOP, f"{SHOP}/history?all=1"], set()
    while waiting and len(done) < 250:
        url = waiting.pop(0)
        if url in done:
            continue
        done.add(url)
        reply = see(site, url, token)
        waiting += [u for _, u in links(reply, url)  # part 1's pages only
                    if to(u) in (SHOP, f"{SHOP}/history", f"{SHOP}/people")
                    or to(u).startswith(f"{SHOP}/commits/")]
    assert len(done) > 10


# --- damaged repos -------------------------------------------------------------------------


def test_a_damaged_repo_is_a_500_page_that_says_nothing_and_others_keep_working(
    site, account, tmp_path
):
    from tgit import objects

    token = account("ada")
    good = new_repo(site, token, "good")
    branch(good, "main", commit(good, {b"a.txt": b"zqhealthy\n"}))

    def path_of(repo, oid):
        return repo / "objects" / oid[:2] / oid[2:]

    def broken(name, kind, cut, *pages):
        repo = new_repo(site, token, name)
        one = commit(repo, {b"d/a.txt": b"zqfirstversion\n"}, message=b"zqone")
        two = commit(repo, {b"d/a.txt": b"zqsecondversion\n"}, one, message=b"zqtwo")
        branch(repo, "main", two)
        root = objects.read_object(repo, two)[1][5:45].decode()
        folder = next(objects.parse_tree(objects.read_object(repo, root)[1]))[2]
        victim = {"blob": objects.hash_object("blob", b"zqsecondversion\n"), "root": root,
                  "folder": folder, "parent": one}[kind]
        path = path_of(repo, victim)
        if cut:
            path.write_bytes(path.read_bytes()[:7])
        else:
            path.unlink()
        for page in pages:
            url = f"/ada/{name}{page}".replace("TIP", two)
            reply = see(site, url, token, 500)
            for hint in (str(tmp_path).encode(), b"objects", b".tgit", victim.encode(), b"C:\\",
                         b"corrupt", b"TgitError", b"zlib", b"pytest"):
                assert hint not in reply.body, (name, page, hint)

    broken("noblob", "blob", False, "?path=d/a.txt", "/commits/TIP")
    broken("cutblob", "blob", True, "?path=d/a.txt", "/commits/TIP")
    broken("noroot", "root", False, "", "?path=d", "/commits/TIP")
    broken("cutfolder", "folder", True, "?path=d", "/commits/TIP")
    broken("noparent", "parent", False, "/history", "/commits/TIP")

    assert "a.txt" in words(see(site, "/ada/good", token))
    assert "zqhealthy" in words(see(site, "/ada/good?path=a.txt", token))


# --- big repos ---------------------------------------------------------------------------


def test_a_long_folder_shows_its_first_entries_and_says_how_many_are_left_out(
    site, account, monkeypatch
):
    from forge import web, web_read

    assert (web.MAX_ENTRIES, web.MAX_LINES) == (1000, 20_000)
    token = account("ada")
    repo = new_repo(site, token)
    files = {b"zqf%d" % n: b"x\n" for n in range(6)} | {b"README.md": b"zqreadme\n"}
    files |= {b"zqdir/in": b"x\n"}
    branch(repo, "main", commit(repo, files))
    asked, real = [], web_read.last_changes
    monkeypatch.setattr(
        web_read, "last_changes",
        lambda repo, oid, entries: asked.append([e.name for e in entries]) or real(
            repo, oid, entries),
    )

    def names(reply):
        return [query(u)["path"][0] for _, u in links(reply, SHOP) if "path" in query(u)]

    monkeypatch.setattr(web, "MAX_ENTRIES", 8)
    whole = see(site, SHOP, token)
    assert len(names(whole)) == 8 and "not shown" not in words(whole)
    monkeypatch.setattr(web, "MAX_ENTRIES", 7)
    reply = see(site, SHOP, token)
    assert names(reply) == names(whole)[:7] and "1 more entry is not shown" in words(reply)
    monkeypatch.setattr(web, "MAX_ENTRIES", 1)
    reply = see(site, SHOP, token)
    assert names(reply) == ["zqdir"] and "7 more entries are not shown" in words(reply)
    assert "zqreadme" in words(reply), "the README counts for the folder, not for the list"
    assert [len(entries) for entries in asked] == [8, 7, 1]


def test_a_file_with_too_many_lines_has_a_note(site, account, monkeypatch):
    from forge import web

    token = account("ada")
    repo = new_repo(site, token)
    branch(repo, "main", commit(repo, {b"three": b"zqline\n" * 3}))
    url = f"{SHOP}?path=three"
    monkeypatch.setattr(web, "MAX_LINES", 3)
    assert words(see(site, url, token)).count("zqline") == 3
    monkeypatch.setattr(web, "MAX_LINES", 2)
    text = words(see(site, url, token))
    assert "Too large to show" in text and "zqline" not in text


def test_a_commit_says_what_its_totals_leave_out(site, account, monkeypatch):
    from forge import web_read

    token = account("ada")
    repo = new_repo(site, token)

    def summary(files, *parents):
        oid = commit(repo, files, *parents)
        branch(repo, "main", oid)
        reply = see(site, commit_url(oid), token)
        (line,) = [n for n in tree(reply).all("p") if n.attrs.get("class") == "summary"]
        return " ".join(line.text().split()), words(reply), oid

    line, _, one = summary({b"a": b"1\n"})
    assert line == "1 file changed, 1 line added, 0 removed"
    line, _, _ = summary({b"a": b"1\n", b"bin": b"\0"}, one)
    assert line == "1 file changed, 0 lines added, 0 removed, not counting 1 file that is not shown"
    many = {b"a": b"1\n", b"bin": b"\0", b"zqc": b"3\n", b"zqd": b"4\n", b"zqe": b"5\n"}
    line, _, _ = summary(many)
    assert line == (
        "5 files changed, 4 lines added, 0 removed, not counting 1 file that is not shown")
    monkeypatch.setattr(web_read, "MAX_LISTED", 3)
    line, text, _ = summary(many)
    assert line == (
        "5 files changed, 2 lines added, 0 removed, not counting 3 files that are not shown")
    assert "zqc" in text and "zqd" not in text and "zqe" not in text
    assert "2 more files are not listed" in text


@pytest.mark.parametrize("message, title, body", [
    (b"zqone\nzqtwo\n\nzqbody\n  zqindented\n\nzqend", "zqone zqtwo",
     "zqbody\n  zqindented\n\nzqend"),
    (b"  \n\t\nzqone\nzqtwo\n\nzqbody", "zqone zqtwo", "zqbody"),
    (b"\r\nzqone\r\n\r\nzqbody\r\nzqend\r\n", "zqone", "zqbody\nzqend"),
    (b"zqone\n \t\n \n\nzqbody", "zqone", "zqbody"),
    ("zqone\n\u00a0\nzqtwo\n\nzqbody".encode(), "zqone \u00a0 zqtwo", "zqbody"),
    (b"zqone", "zqone", ""),
    (b"\n \n", "", ""),
])
def test_the_body_of_a_message_is_what_follows_the_subject(message, title, body):
    from forge import web_repo
    from tgit.history import subject

    assert subject(message.decode()) == title
    assert web_repo.body_of(message.decode()) == body


def test_a_skip_has_up_to_18_digits(site, account):
    token = account("ada")
    repo = new_repo(site, token)
    branch(repo, "main", commit(repo, {b"a": b"1\n"}))
    page = f"{SHOP}/history"
    for skip in ["1000000000", "9" * 18]:
        reply = see(site, f"{page}?skip={skip}", token)
        assert commit_links(reply, page) == []
    assert len(commit_links(see(site, f"{page}?skip={'0' * 18}", token), page)) == 1
    for skip in ["", "9" * 19, "-1", "+1", "abc", "%D9%A3"]:
        see(site, f"{page}?skip={skip}", token, 404)


def test_spaces_in_names_can_be_seen(site, account):
    token = account("ada")
    repo = new_repo(site, token)
    oid = commit(repo, {b" zq  dir/ zq  file ": b"x\n"})
    branch(repo, "main", oid)
    inside = "path=%20zq%20%20dir"
    css = ask(site, "/static/style.css").body.decode()
    assert re.search(r"\.name\s*\{[^}]*white-space:\s*pre-wrap", css)
    for url, name, times in [
        (SHOP, " zq  dir", 1),  # the row
        (f"{SHOP}?{inside}", " zq  dir", 1),  # the way to the folder
        (f"{SHOP}?{inside}", " zq  file ", 1),
        (f"{SHOP}?{inside}/%20zq%20%20file%20", " zq  file ", 2),  # the way and the head
        (commit_url(oid), " zq  dir/ zq  file ", 1),
    ]:
        root = tree(see(site, url, token)).walk()
        holders = [n for n in root if name in n.children and n.tag != "title"]
        assert len(holders) == times, (url, name)
        assert all("name" in n.attrs.get("class", "").split() for n in holders), (url, name)


# --- the drawn lines ---------------------------------------------------------------------


def drawn(reply):
    """For each row of the history: (width, x of the dot, [(shape, colour)])."""
    rows = []
    for svg in tree(reply).all("svg"):
        for dot in svg.all("circle"):
            paths = [(p.attrs["d"], p.attrs["stroke"]) for p in svg.all("path")]
            rows.append((int(svg.attrs["width"]), int(dot.attrs["cx"]), paths))
    return rows


def ends(shape):
    """((x, y) where a line starts, (x, y) where it stops)."""
    start = re.match(r"M(\d+) (\d+)", shape)
    x, y = int(start[1]), int(start[2])
    if "V" in shape:
        return (x, y), (x, int(shape.rsplit("V", 1)[1]))
    return (x, y), tuple(int(n) for n in shape.split()[-2:])


def test_the_lines_of_a_branch_and_its_merge(site, account):
    token = account("ada")
    repo = new_repo(site, token)
    a = commit(repo, {b"f": b"1\n"})
    b = commit(repo, {b"f": b"2\n"}, a, when=NOON + 1)
    c = commit(repo, {b"f": b"3\n"}, a, when=NOON + 2)
    m = commit(repo, {b"f": b"4\n"}, b, c, when=NOON + 3)
    branch(repo, "main", m)
    page = f"{SHOP}/history"
    reply = see(site, page, token)
    order = commit_links(reply, page)
    assert order == [m, c, b, a]
    rows = dict(zip(order, drawn(reply)))
    left, right = 14, 38
    lines = {oid: {ends(shape) for shape, _ in paths} for oid, (_, _, paths) in rows.items()}
    # c comes first, so its lane, the right one, waits for a. b bends over to it.
    assert {oid: x for oid, (_, x, _) in rows.items()} == {m: left, c: right, b: left, a: right}
    assert lines == {
        m: {((left, 36), (left, 72)), ((left, 36), (right, 72))},
        c: {((left, 0), (left, 72)), ((right, 0), (right, 36)), ((right, 36), (right, 72))},
        b: {((left, 0), (left, 36)), ((right, 0), (right, 72)), ((left, 36), (right, 72))},
        a: {((right, 0), (right, 36))},
    }
    colours = {ends(shape)[0][0]: colour for shape, colour in rows[c][2]}
    assert colours[left] != colours[right]


def test_lanes_from_the_12th_on_share_the_12th(site, account):
    token = account("ada")
    repo = new_repo(site, token)
    base = commit(repo, {b"f": b"0\n"})
    sides = [commit(repo, {b"f": b"%d\n" % n}, base, when=NOON + 100 - n) for n in range(15)]
    branch(repo, "main", commit(repo, {b"f": b"m\n"}, *sides, when=NOON + 200))
    rows = drawn(see(site, f"{SHOP}/history", token))
    assert len(rows) == 17
    assert {width for width, _, _ in rows} == {12 * 24 + 8}
    twelfth = 14 + 24 * 11
    assert max(x for _, x, _ in rows) == twelfth
    for _, x, paths in rows:
        assert len(set(paths)) == len(paths), "a path is drawn twice"
        for shape, _ in paths:
            assert all(0 < end[0] <= twelfth for end in ends(shape)), shape


# --- small things that are easy to get wrong ----------------------------------------------


def test_the_time_shown_is_the_authors(site, account):
    token = account("ada")
    repo = new_repo(site, token)
    oid = commit(repo, {b"f": b"1\n"}, stored=NOON + 24 * 60 * 60)  # as after a rebase
    branch(repo, "main", oid)
    for page, times in [(SHOP, 2), (f"{SHOP}/history", 1), (commit_url(oid), 1)]:
        text = words(see(site, page, token))
        assert text.count(SHOWN) == times and "25 Dec" not in text, page


def test_hunk_headers_and_line_numbers_are_those_of_git(site, account):
    token = account("ada")
    repo = new_repo(site, token)
    old = [b"line %d\n" % n for n in range(1, 121)]
    new = old[:4] + [b"added\n"] * 3 + old[4:36] + [b"third\n"]  # this hunk crosses line 40
    new += old[37:59] + [b"other\n"] + old[60:99] + old[101:]
    one = commit(repo, {b"long": b"".join(old), b"short": b"a\n", b"gone": b"x\n"})
    two = commit(repo, {b"long": b"".join(new), b"short": b"b\n", b"new": b"y\n"}, one)
    branch(repo, "main", two)
    diff = run_git("diff", "--no-indent-heuristic", one, two, cwd=repo).decode()
    headers = re.findall(r"^@@ .*", diff, re.MULTILINE)
    assert "@@ -1 +1 @@" in headers and "@@ -0,0 +1 @@" in headers and len(headers) == 7

    # Git's own numbers: count from each header on, as `patch` does
    expected, a, b = [], 0, 0
    for line in diff.splitlines():
        if line.startswith("@@"):
            a, b = (int(n) for n in re.match(r"@@ -(\d+)\S* \+(\d+)", line).groups())
        elif line[0] in " +-" and not line.startswith(("+++", "---")):
            expected.append((str(a) if line[0] != "+" else "", str(b) if line[0] != "-" else "",
                             line[0], line[1:]))
            a, b = a + (line[0] != "+"), b + (line[0] != "-")

    root = tree(see(site, commit_url(two), token))
    named = [(n.attrs.get("class", "").split()[:1], n) for n in root.all("div")]
    assert [n.text() for kind, n in named if kind == ["hunk"]] == headers
    rows = [tuple(cell.text() for cell in n.all("span")) for kind, n in named if kind == ["line"]]
    assert rows == expected


def test_newer_commits_leads_to_the_page_before(site, account, monkeypatch):
    from forge import web

    monkeypatch.setattr(web, "PAGE", 2)
    token = account("ada")
    repo = new_repo(site, token)
    made = []
    for n in range(7):
        made.append(commit(repo, {b"n": b"%d\n" % n}, *made[-1:], when=NOON + n))
    branch(repo, "main", made[-1])
    branch(repo, "trunk", made[-1])
    made.reverse()

    def newer(reply, page):
        return [u for n, u in links(reply, page) if n.text() == "Newer commits"]

    page = f"{SHOP}/history?at=trunk&skip=6"
    for skip in (4, 2, 0):
        (page,) = newer(see(site, page, token), page)
        assert query(page)["at"] == ["trunk"]
        reply = see(site, page, token)
        assert commit_links(reply, page) == made[skip:skip + 2]
    assert newer(reply, page) == []


def test_a_plus_in_a_name_is_not_a_space(site, account):
    token = account("ada")
    repo = new_repo(site, token)
    branch(repo, "main", commit(repo, {b"zq+a": b"zqplus\n", b"zq a": b"zqspace\n",
                                       b"d+e/in": b"zqin\n"}))
    top = see(site, SHOP, token)
    for name, content in [(b"zq+a", "zqplus"), (b"zq a", "zqspace")]:
        _, url = entry_link(top, SHOP, name)
        assert content in words(see(site, url, token))
    _, url = entry_link(top, SHOP, b"d+e")
    _, url = entry_link(see(site, url, token), url, b"in")
    assert "zqin" in words(see(site, url, token))


def test_a_character_that_turns_the_text_around_is_written_out(site, account):
    token = account("ada")
    repo = new_repo(site, token)
    turn = "\u202e".encode()
    oid = commit(repo, {b"zqname" + turn + b"gpj": b"zqline" + turn + b"end\n"},
                 message=b"zqtitle" + turn + b"end\n\nzqbody" + turn + b"end",
                 author=b"zqwho" + turn + b"end <a@example.com>")
    branch(repo, "main", oid)
    branch(repo, "zqbranch\u202eend", oid)
    file = f"{SHOP}?path=zqname%E2%80%AEgpj"
    for page, wanted in [
        (SHOP, ["zqname", "zqtitle", "zqwho", "zqbranch"]),
        (file, ["zqname", "zqline"]),
        (f"{SHOP}/history", ["zqtitle", "zqwho", "zqbranch"]),
        (commit_url(oid), ["zqname", "zqline", "zqtitle", "zqbody", "zqwho"]),
    ]:
        reply = see(site, page, token)
        text = "".join(data_of(reply))
        assert "\u202e" not in text, page
        for word in wanted:
            assert word + "\\u202e" in text, (page, word)
