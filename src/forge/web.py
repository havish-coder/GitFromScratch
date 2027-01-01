"""The web pages: who is signed in, what a form may change, and how a page is made.

Invariant: a page never shows more than the API would tell the same person, and a POST
changes nothing unless it comes from a page of this server and from somebody allowed to.
"""

import io
import logging
import re
from pathlib import Path
from urllib.parse import parse_qs, urlencode

import psycopg
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from forge import (
    auth, db, web_db, web_deploys, web_issues, web_pulls, web_read, web_repo, web_runs)
from forge.app import FAULTS, RANK, find_access, read_body
from tgit.repo import TgitError

COOKIE = "tinyforge"
MONTH = 30 * 24 * 60 * 60  # seconds: as long as auth.log_in lets a token live
FORM_LIMIT = 64 * 1024
TEXT_LIMIT = 256 * 1024  # of a form with a text in it: a browser makes 64 KiB of text longer
ROLES = ("read", "write", "admin")
PAGE = 50  # commits on one page of the history        (these three are read at call time)
MAX_ENTRIES = 1000  # entries of a folder on its page
MAX_LINES = 20_000  # a file with more lines isn't shown
HERE = Path(__file__).parent
TYPES = {".css": "text/css; charset=utf-8", ".woff2": "font/woff2", ".svg": "image/svg+xml"}
# Every answer of the pages carries these. A browser may load only our own files, and may
# run no script at all.
SAFE = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; font-src 'self'; img-src 'self'; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}
PRIVATE = {**SAFE, "Cache-Control": "no-store"}  # for all but the static files
log = logging.getLogger("forge")

templates = Environment(
    loader=FileSystemLoader(HERE / "templates"), autoescape=True, undefined=StrictUndefined
)


# --- answers ---------------------------------------------------------------------


def render(template, status=200, headers=None, **values):
    """The one way to a page: every template is filled and every header is set here."""
    values = {"user": None, "message": None, **values}
    page = templates.get_template(template).render(values)
    return HTMLResponse(page, status, {**(headers or {}), **PRIVATE})


def redirect(to):
    """303: the browser fetches `to` with GET, so a reload doesn't send the form again."""
    return RedirectResponse(to, 303, PRIVATE)


def local_path(wanted):
    """`wanted` if it is a path on this server, else "/".

    "//host" and "/\\host" lead a browser to another server, and a control character could
    be dropped by the browser and leave one of those.
    """
    return wanted if re.fullmatch(r"/(?![/\\])[^\x00-\x1f\x7f-\x9f]*", wanted) else "/"


# --- faults ----------------------------------------------------------------------


class SignedOut(Exception):
    """The page needs a login."""


def to_login(request, error):
    """Ask to sign in and remember the page. The same answer whether the page exists."""
    if request.method not in ("GET", "HEAD"):
        return redirect("/login")  # a form can't be sent again by a redirect
    wanted = request.scope["raw_path"].decode("latin-1")  # still percent-encoded
    query = request.scope["query_string"].decode("latin-1")
    if query:
        wanted += "?" + query
    return redirect("/login?" + urlencode({"next": wanted}))


def error_page(code, text, headers=None):
    """It holds nothing of the request, so "hidden" and "not there" look the same."""
    return render("error.html", code, headers, code=code, text=text)


def refused(request, error):
    return error_page(error.status_code, error.detail, error.headers)


def fault(code, text, reason):
    """A handler for one line of app.FAULTS, so pages and API name faults the same."""

    def handle(request, error):
        if isinstance(error, psycopg.Error):
            log.error("database error: %s", type(error).__name__)  # never its text
        elif code == 500 and isinstance(error, TgitError):
            log.error("repository error: %s", error)
        return error_page(code, text or str(error))

    return handle


HANDLERS = {kind: fault(*line) for kind, line in FAULTS.items()}
HANDLERS |= {SignedOut: to_login, HTTPException: refused}
HANDLERS[web_read.Missing] = lambda request, error: error_page(404, "Not Found")


# --- the checks ------------------------------------------------------------------


def check_origin(request):
    """403 unless the form was on a page of this server.

    A browser sends our cookie with a form of any page on 127.0.0.1, whatever its port,
    but it also says in Origin which page that was, and a page can't fake it.
    """
    host = request.headers.get("host", "")
    if not host or request.headers.get("origin") not in (f"http://{host}", f"https://{host}"):
        raise HTTPException(403, "this form was not sent by a page of this server")


async def read_form(request, limit=None):
    """{field: first value}. A missing field reads as "" with .get(name, "")."""
    buffer = io.BytesIO()
    await read_body(request, buffer, limit or FORM_LIMIT)
    fields = parse_qs(buffer.getvalue().decode("latin-1"), keep_blank_values=True)
    return {name: values[0] for name, values in fields.items()}


def post(path, handler):
    """A POST route. The Origin is checked here, so no handler can forget it."""

    async def checked(request):
        check_origin(request)
        return await handler(request)

    return Route(path, checked, methods=["POST"])


# --- the site --------------------------------------------------------------------


def create_pages(pool, storage):
    """The app of everything that isn't under /api."""

    # --- who and what: the handlers below ask only these two ---------------------

    def signed_in(request):
        """The db.User of the cookie, or None."""
        token = request.cookies.get(COOKIE)
        if not token:
            return None
        with pool.connection() as conn:
            return auth.who(conn, token)

    def require_user(request):
        user = signed_in(request)
        if user is None:
            raise SignedOut()
        return user

    def access(request, user, needed):
        """app.Access to the repo in the address, or 404 or 403."""
        params = request.path_params
        return find_access(pool, params["owner"], params["name"], user, needed)

    # --- accounts ----------------------------------------------------------------

    def account_page(kind, status=200, name="", wanted="/", message=None):
        return render(
            "account.html", status, kind=kind, name=name, wanted=wanted, message=message
        )

    def log_in(name, password):
        with pool.connection() as conn:
            return auth.log_in(conn, name, password)

    def sign_up(name, password):
        with pool.connection() as conn:  # user and token: both or neither
            auth.sign_up(conn, name, password)
            return auth.log_in(conn, name, password)

    def signed_in_at(token, to):
        reply = redirect(to)
        reply.set_cookie(COOKIE, token, max_age=MONTH, path="/", httponly=True, samesite="lax")
        return reply

    def login_form(request):
        if signed_in(request):
            return redirect("/")
        return account_page("login", wanted=local_path(request.query_params.get("next", "")))

    async def login(request):
        form = await read_form(request)
        name, wanted = form.get("name", ""), local_path(form.get("next", ""))
        token = await run_in_threadpool(log_in, name, form.get("password", ""))
        if token is None:
            return account_page("login", 401, name, wanted, "wrong name or password")
        return signed_in_at(token, wanted)

    def signup_form(request):
        if signed_in(request):
            return redirect("/")
        return account_page("signup")

    async def signup(request):
        form = await read_form(request)
        name = form.get("name", "")
        try:
            token = await run_in_threadpool(sign_up, name, form.get("password", ""))
        except (auth.BadName, auth.BadPassword) as error:
            return account_page("signup", 422, name, message=str(error))
        except db.Taken:
            return account_page("signup", 409, name, message="that name is taken")
        return signed_in_at(token, "/")

    async def logout(request):
        await run_in_threadpool(require_user, request)
        await read_form(request)  # first: a body that is too large changes nothing

        def forget():
            with pool.connection() as conn:
                auth.log_out(conn, request.cookies[COOKIE])

        await run_in_threadpool(forget)
        reply = redirect("/login")
        reply.delete_cookie(COOKIE, path="/", httponly=True, samesite="lax")
        return reply

    # --- home and new repo -------------------------------------------------------

    def home_page(user, status=200, name="", message=None):
        with pool.connection() as conn:
            repos = web_db.repos_of(conn, user.id)
        return render(
            "home.html", status, user=user, repos=repos, name=name, message=message
        )

    def home(request):
        return home_page(require_user(request))

    def make_repo(user, name):
        try:
            auth.check_repo_name(name)
            with pool.connection() as conn:  # row and folder: if the folder fails, no row
                repo = db.add_repo(conn, user.id, name)
                storage.create(repo.id)
        except auth.BadName as error:
            return home_page(user, 422, name, str(error))
        except db.Taken:
            return home_page(user, 409, name, "that name is taken")
        return redirect(f"/{repo.owner}/{repo.name}")

    def only_post(request):
        raise HTTPException(405, headers={"Allow": "POST"})

    async def new_repo(request):
        user = await run_in_threadpool(require_user, request)
        form = await read_form(request)
        return await run_in_threadpool(make_repo, user, form.get("name", ""))

    # --- a repo ------------------------------------------------------------------

    def repo_page(template, found, tab, status=200, **values):
        """A page under the repo's band. People is a tab only for who may open it."""
        return render(
            template, status, user=found.user, repo=found.repo, tab=tab,
            is_admin=RANK[found.role] >= RANK["admin"], **values,
        )

    def reading(tab, page):
        """A GET page about the repo's content: web_repo makes it, for any reader."""

        def show(request):
            found = access(request, require_user(request), "read")
            base = f"/{found.repo.owner}/{found.repo.name}"
            template, values = page(storage.folder(found.repo.id), base, request)
            return repo_page(
                template, found, tab, can_write=RANK[found.role] >= RANK["write"], **values
            )

        return show

    def content(folder, base, request):
        return web_repo.files(folder, base, request, MAX_ENTRIES, MAX_LINES)

    def history(folder, base, request):
        return web_repo.history(folder, base, request, PAGE)

    # --- issues, pull requests, rules, runs and deployments ----------------------

    def pull_answer(found, tab, page, *sent):
        """What web_pulls and its like made: a page, or the address to go to."""
        repo = found.repo
        here = web_pulls.Here(
            (pool, storage, found.user, repo.owner, repo.name), found.user, found.role,
            storage.folder(repo.id), f"/{repo.owner}/{repo.name}",
        )
        made = page(here, *sent)
        if isinstance(made, str):
            return redirect(made)
        template, status, values = made
        return repo_page(template, found, tab, status, **values)

    def pull_page(needed, page, tab="pulls"):
        def show(request):
            found = access(request, require_user(request), needed)
            return pull_answer(found, tab, page, request)

        return show

    def pull_action(needed, act, tab="pulls"):
        async def handle(request):
            def allowed():
                return access(request, require_user(request), needed)

            found = await run_in_threadpool(allowed)
            form = await read_form(request, TEXT_LIMIT)
            return await run_in_threadpool(pull_answer, found, tab, act, request, form)

        return handle

    # --- people ------------------------------------------------------------------

    def people_page(found, status=200, name="", message=None):
        with pool.connection() as conn:
            people = web_db.people_of(conn, found.repo.id)
        return repo_page(
            "people.html", found, "people", status,
            people=people, roles=ROLES, name=name, message=message,
        )

    def show_people(request):
        return people_page(access(request, require_user(request), "admin"))

    def change_role(found, name, role):
        if role not in (*ROLES, "none"):  # a missing role must not remove one
            return people_page(found, 422, name, "role: read, write, admin or none")
        try:
            with pool.connection() as conn:
                other = db.find_user(conn, name)
                if other:
                    role = None if role == "none" else role
                    db.set_role(conn, found.repo.id, other[0].id, role)
        except db.OwnerRole:
            return people_page(found, 409, name, "the owner's role can't be changed")
        if other is None:  # after the block: the page takes a connection of its own
            return people_page(found, 404, name, "no such user")
        return redirect(f"/{found.repo.owner}/{found.repo.name}/people")

    async def set_person(request):
        def allowed():
            return access(request, require_user(request), "admin")

        found = await run_in_threadpool(allowed)
        form = await read_form(request)
        return await run_in_threadpool(
            change_role, found, form.get("user", ""), form.get("role", "")
        )

    # --- static files ------------------------------------------------------------

    # Only a file found here is served, so no address can lead out of the folder.
    files = {
        path.relative_to(HERE / "static").as_posix(): path
        for path in (HERE / "static").rglob("*")
        if path.suffix in TYPES
    }

    def static(request):
        path = files.get(request.path_params["path"])
        if path is None:
            raise HTTPException(404, "Not Found")
        return Response(path.read_bytes(), headers=SAFE, media_type=TYPES[path.suffix])

    # The first route that fits wins, so fixed addresses stand before /{owner}/{name}.
    pages = Starlette(
        exception_handlers=HANDLERS,
        routes=[
            Route("/", home),
            Route("/static/{path:path}", static),
            Route("/login", login_form),
            post("/login", login),
            Route("/new/account", signup_form),
            post("/new/account", signup),
            post("/logout", logout),
            post("/new/repo", new_repo),
            Route("/new/repo", only_post),  # else a GET would be the repo "repo" of "new"
            Route("/{owner}/{name}", reading("files", content)),
            Route("/{owner}/{name}/history", reading("history", history)),
            Route("/{owner}/{name}/commits/{hash}", reading("history", web_repo.one_commit)),
            Route("/{owner}/{name}/people", show_people),
            post("/{owner}/{name}/people", set_person),
            Route("/{owner}/{name}/issues", pull_page("read", web_issues.listing, "issues")),
            Route("/{owner}/{name}/issues/new", pull_page("read", web_issues.new_form, "issues")),
            Route("/{owner}/{name}/issues/{number}", pull_page("read", web_issues.show, "issues")),
            *(
                # Closing may need more than this: issues.py asks for it.
                post(f"/{{owner}}/{{name}}/issues/{path}", pull_action("read", act, "issues"))
                for path, act in [
                    ("new", web_issues.open_new),
                    ("{number}/comments", web_issues.comment),
                    ("{number}/close", web_issues.close),
                    ("{number}/reopen", web_issues.reopen),
                ]
            ),
            Route("/{owner}/{name}/pulls", pull_page("read", web_pulls.listing)),
            Route("/{owner}/{name}/pulls/new", pull_page("write", web_pulls.new_form)),
            post("/{owner}/{name}/pulls/new", pull_action("write", web_pulls.open_new)),
            Route("/{owner}/{name}/pulls/{number}", pull_page("read", web_pulls.show)),
            Route("/{owner}/{name}/pulls/{number}/changes", pull_page("read", web_pulls.changes)),
            *(
                post(f"/{{owner}}/{{name}}/pulls/{{number}}/{end}", pull_action(needed, act))
                for end, needed, act in [
                    ("comments", "read", web_pulls.comment),
                    ("reviews", "write", web_pulls.review),
                    ("merge", "write", web_pulls.merge),
                    ("close", "read", web_pulls.close),
                ]
            ),
            Route("/{owner}/{name}/rules", pull_page("admin", web_pulls.rules, "rules")),
            post("/{owner}/{name}/rules", pull_action("admin", web_pulls.save_rules, "rules")),
            Route("/{owner}/{name}/runs", pull_page("read", web_runs.listing, "actions")),
            Route("/{owner}/{name}/runs/new",
                  pull_page("write", web_runs.new_form, "actions")),
            post("/{owner}/{name}/runs/new", pull_action("write", web_runs.start, "actions")),
            Route("/{owner}/{name}/runs/{number}",
                  pull_page("read", web_runs.show, "actions")),
            # A job may be called "again" or "cancel": GET shows it, POST is the button.
            Route("/{owner}/{name}/runs/{number}/{job}",
                  pull_page("read", web_runs.show_job, "actions")),
            post("/{owner}/{name}/runs/{number}/again",
                 pull_action("write", web_runs.run_again, "actions")),
            post("/{owner}/{name}/runs/{number}/cancel",
                 pull_action("write", web_runs.cancel, "actions")),
            Route("/{owner}/{name}/deployments",
                  pull_page("read", web_deploys.overview, "deployments")),
            Route("/{owner}/{name}/deployments/{number}",
                  pull_page("read", web_deploys.show, "deployments")),
            *(
                post(f"/{{owner}}/{{name}}/{path}", pull_action(needed, act, "deployments"))
                for path, needed, act in [
                    ("deployments/settings", "admin", web_deploys.settings),
                    ("deployments/{number}/approve", "admin", web_deploys.approve),
                    ("deployments/{number}/reject", "admin", web_deploys.reject),
                    # For prod, deploys.py asks for more than this.
                    ("deployments/{number}/again", "write", web_deploys.again),
                    ("environments/{stage}/rollback", "write", web_deploys.rollback),
                ]
            ),
        ],
    )
    pages.router.redirect_slashes = False
    return pages


def create_site(api, pool, storage):
    """One ASGI app: /api goes to `api` untouched, everything else is a page."""
    pages = create_pages(pool, storage)

    async def site(scope, receive, send):
        path = scope.get("path", "")
        is_api = scope["type"] == "http" and (path == "/api" or path.startswith("/api/"))
        await (api if is_api else pages)(scope, receive, send)

    return site
