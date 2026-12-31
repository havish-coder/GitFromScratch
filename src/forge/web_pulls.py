"""The pages of pull requests and of the rules for main.

Invariant: every fact and every change goes through the functions of pulls.py, which check
role, limits and rules themselves. So a page can only say what the API says, and do what it
allows. Every form carries the commit its page showed: nobody decides about commits they
haven't seen.

A page function gives (template, status, values); an action gives that too, or the address
to go to when it is done.
"""

import re
import unicodedata
from collections import defaultdict, namedtuple
from datetime import datetime
from urllib.parse import quote

from starlette.exceptions import HTTPException

from forge import issues, issues_db, pulls, runs, web_read
from forge.app import RANK
from forge.storage import Rejected
from forge.web_repo import file_diff, parameters, shown, when
from tgit import refs
from tgit.history import merge_bases

STATES = ("open", "merged", "closed", "all")
VERDICTS = ("approve", "request changes", "withdraw")
SAID = {
    "approve": "approved", "request changes": "asks for changes", "withdraw": "took the review back"
}
REASONS = {  # what a refused form says, by the reason of the API
    "exists": "this branch already has an open pull request",
    "no branch": "this branch or the main branch doesn't exist yet: push it first",
    "head moved": "the branch has moved since you opened this page: look at the new commits, "
                  "then decide again",
    "own": "you can't review your own pull request",
    "not open": "this pull request is already merged or closed",
    "gone": "the source branch was deleted",
    "nothing": "the main branch already has all of these commits",
    "impossible": "TinyForge can't merge or compare these two branches",
    "conflicts": "there are conflicts to fix first",
    "behind": "the branch has to be brought up to date first",
    "changes requested": "someone asks for changes",
    "approvals": "it needs more approvals",
    "checks": "a required check hasn't passed",
    "closed": "this issue is already closed",
    "open": "this issue is already open",
}

# at: the first arguments of the functions in pulls.py; base: "/owner/name"
Here = namedtuple("Here", "at user role folder base")


# --- helpers -------------------------------------------------------------------


def moment(text):
    """A time of the API as the pages write it."""
    return text and when(int(datetime.fromisoformat(text).timestamp()))


def paragraphs(text):
    """A text of several lines, as it may stand on a page."""
    return "\n".join(shown(line.removesuffix("\r")) for line in text.split("\n"))


def linker(here, texts):
    """A function that cuts a text for the page into parts, [(text, address or None)], where
    each #12 that this repo has is a link. `texts` are all the texts it will be asked for, so
    that the database is asked once."""
    numbers = {int(number) for text in texts for number in issues_db.MENTION.findall(text)}
    kinds = issues.kinds(*here.at, numbers=numbers) if numbers else {}

    def cut(text):
        parts, end = [], 0
        for found in issues_db.MENTION.finditer(text):
            number = int(found[1])
            if number in kinds:
                parts.append((text[end:found.start()], None))
                parts.append((found[0], f"{here.base}/{kinds[number]}/{number}"))
                end = found.end()
        parts.append((text[end:], None))
        return [part for part in parts if part[0]]

    return cut


def typed_text(form, name):
    """What was typed, with the line ends of our files instead of a browser's."""
    return form.get(name, "").replace("\r\n", "\n")


def again(text):
    """What was typed, to stand in the form again: without what a page can't hold."""
    return "".join(c for c in text if c in "\t\n" or unicodedata.category(c) not in ("Cc", "Cs"))


def number_of(request):
    text = request.path_params["number"]
    if not re.fullmatch("[1-9][0-9]{0,8}", text):
        raise web_read.Missing("number")
    return int(text)


def refusal(action, *args, **kwargs):
    """(None, what it gave), or ((code, text), None) if the page should say why not."""
    try:
        return None, action(*args, **kwargs)
    except Rejected as error:
        return (409, REASONS.get(error.reason, error.reason)), None
    except HTTPException as error:
        if error.status_code != 422:
            raise
        return (422, error.detail), None


def require_text(text):
    if not text.strip():
        raise HTTPException(422, "write something first")


def which(request, states):
    """(state, before) of a list's address, or 404."""
    query = parameters(request)
    state = query.get(b"state", b"open").decode("latin-1")
    before = query.get(b"before")
    if state not in states or before and not re.fullmatch(rb"[1-9][0-9]{0,8}", before):
        raise web_read.Missing("list")
    return state, before and int(before)


def may_write(here):
    return RANK[here.role] >= RANK["write"]


def plural(count, word):
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


# --- the list, and opening one -------------------------------------------------


def listing(here, request):
    state, before = which(request, STATES)
    found = pulls.list_pulls(*here.at, state=state, before=before)
    page = here.base + "/pulls"
    rows = [
        {
            "href": f"{page}/{pull['number']}", "number": pull["number"],
            "title": shown(pull["title"]), "author": pull["author"],
            "source": shown(pull["source"]), "state": pull["state"],
            "opened": moment(pull["opened"]),
        }
        for pull in found["pulls"]
    ]
    older = f"{page}?state={state}&before={rows[-1]['number']}" if found["more"] else None
    return "pulls.html", 200, {
        "states": [(name, f"{page}?state={name}", name == state) for name in STATES],
        "state": state, "rows": rows, "older": older,
        "newest": f"{page}?state={state}" if before else None,
        "new_url": page + "/new" if may_write(here) else None,
    }


def new_form(here, request, refused=(200, None), source="", title="", body=""):
    main = refs.read_head(here.folder)[0]
    source = source or parameters(request).get(b"source", b"").decode("utf-8", "replace")
    names = [name for name in refs.branches(here.folder) if name != main]
    return "pull_new.html", refused[0], {
        "main": shown(main), "message": refused[1],
        "options": [(name, shown(name), name == source) for name in names],
        "title": again(title), "body": again(body),
    }


def open_new(here, request, form):
    sent = {name: typed_text(form, name) for name in ("source", "title", "body")}
    refused, made = refusal(pulls.open_pull, *here.at, **sent)
    if refused:
        return new_form(here, request, refused, **sent)
    return f"{here.base}/pulls/{made['number']}"


# --- one pull request ----------------------------------------------------------


def missing(pull, main, source):
    """[(short, sentence)] of what stops the merge, in the order of the contract."""
    approvals = pull["approvals"]
    names = [
        f"{shown(check['name'])} ({check['state']})" for check in pull["checks"]
        if check["required"] and check["state"] != "success"
    ]
    against = [r["user"] for r in pull["reviews"] if r["counts"] and r["verdict"] == VERDICTS[1]]
    sentences = {
        "gone": f"The branch {source} was deleted. Push it again to go on.",
        "nothing": f"{main} already has all of these commits.",
        "impossible": "TinyForge can't merge these two branches: they have no common start, or "
                      "more than one, or files it can't merge. Merge them on your own computer.",
        "conflicts": f"{source} and {main} changed the same lines. Somebody has to choose.",
        "behind": f"{source} lacks {plural(pull['behind'], 'commit')} of {main}.",
        "changes requested": f"Changes are asked for by {', '.join(against)}.",
        "approvals": f"{approvals['have']} of {approvals['need']} approvals.",
        "checks": f"Checks that haven't passed: {', '.join(names)}.",
    }
    return [sentences[word] for word in pull["blocked"] if word in sentences]


def show(here, request, refused=(200, None), comment="", review="", verdict=""):
    """The conversation. After a refusal: as it is now, with the reason and what was typed."""
    number = number_of(request)
    pull = pulls.show_pull(*here.at, number=number)
    commits = pulls.pull_commits(*here.at, number=number)
    comments = pulls.list_comments(*here.at, number=number)["comments"]
    link = linker(here, [pull["body"], *(said["body"] for said in comments + pull["reviews"])])
    page, head = f"{here.base}/pulls/{number}", pull["head"]
    main, source = shown(refs.read_head(here.folder)[0]), shown(pull["source"])
    is_open, is_author = pull["state"] == "open", pull["author"] == here.user.name
    # Commits that no branch reaches any more have no page of their own.
    linked = bool(head) and web_read.reaches(here.folder, head)
    links = runs.check_links(*here.at, commit=head) if head else {}
    return "pull.html", refused[0], {
        "message": refused[1], "page": page, "number": number, "head": head,
        "title": shown(pull["title"]), "body": link(paragraphs(pull["body"])),
        "state": pull["state"], "author": pull["author"], "opened": moment(pull["opened"]),
        "fixes": [
            issue | {"title": shown(issue["title"]),
                     "href": f"{here.base}/issues/{issue['number']}"}
            for issue in pull["fixes"]
        ],
        "will_close": is_open and any(issue["state"] == "open" for issue in pull["fixes"]),
        "main": main, "source": source,
        "ended": pull["ended"] and pull["ended"] | {
            "at": moment(pull["ended"]["at"]),
            "href": f"{here.base}/commits/{pull['ended']['commit']}"},
        "ahead": plural(pull["ahead"], "commit"), "behind": plural(pull["behind"], "commit"),
        "is_behind": pull["behind"] > 0,
        "missing": missing(pull, main, source),
        "fix": pull["merge"] == "conflicts" or "behind" in pull["blocked"],
        "conflicts": [shown(path) for path in pull["conflicts"]],
        "approvals": pull["approvals"],
        "checks": [
            check | {"name": shown(check["name"]), "href": run_href(here, links, check["name"])}
            for check in pull["checks"]
        ],
        "commits": [
            {
                "short": commit["commit"][:7],
                "href": f"{here.base}/commits/{commit['commit']}" if linked else None,
                "subject": shown(commit["subject"]) or "(no message)",
                "author": shown(commit["author"]),
                "time": moment(commit["date"]) or "a time out of range",
            }
            for commit in commits["commits"]
        ],
        "more_commits": commits["more"],
        "talk": talk(page, head, comments, pull["reviews"], link),
        "can_comment": head is not None,
        "can_review": is_open and head is not None and may_write(here) and not is_author,
        "can_merge": is_open and may_write(here) and not pull["blocked"],
        "can_close": is_open and (may_write(here) or is_author),
        "comment": again(comment), "review": again(review),
        "verdicts": [(name, name == verdict) for name in VERDICTS],
    }


def run_href(here, links, check):
    """The page of the job that wrote this check, or of its run if the file couldn't be used;
    None for a check from outside."""
    if check not in links:
        return None
    number, job = links[check]
    return f"{here.base}/runs/{number}" + (f"/{job}" if job else "")


def talk(page, head, comments, reviews, link):
    """Comments and each person's newest review, oldest first."""
    entries = []
    for comment in comments:
        old = comment["commit"] != head
        where = comment["path"] and f"{shown(comment['path'])}, line {comment['line']}"
        entries.append((comment["created"], {
            "id": f"c{comment['id']}", "user": comment["user"], "said": "commented",
            "where": where, "href": where and not old and f"{page}/changes#c{comment['id']}",
            "mark": "outdated" if old and where else "on an older commit" if old else None,
            "time": moment(comment["created"]), "body": link(paragraphs(comment["body"])),
        }))
    for review in reviews:
        mark = None
        if not review["counts"] and review["verdict"] != "withdraw":
            mark = "doesn't count now"
            if review["verdict"] == "approve" and review["commit"] != head:
                mark = "for an older commit, so it doesn't count"
        entries.append((review["created"], {
            "id": f"r-{review['user']}", "user": review["user"], "said": SAID[review["verdict"]],
            "where": None, "href": None, "mark": mark, "time": moment(review["created"]),
            "body": link(paragraphs(review["body"])),
        }))
    return [entry for _, entry in sorted(entries, key=lambda pair: pair[0])]


# --- the changes, with comments on lines ---------------------------------------


def changes(here, request):
    query = parameters(request)
    wanted = tuple(query.get(name, b"") for name in (b"path", b"side", b"line"))
    return changes_page(here, number_of(request), wanted)[0]


def changes_page(here, number, wanted, refused=(200, None), comment=""):
    """(the page, whether the line `wanted`, (path, side, line) in bytes, is on it).

    A line's number is a link to this page with the form open below that line: that way it
    works without any script.
    """
    pull = pulls.show_pull(*here.at, number=number)
    comments = pulls.list_comments(*here.at, number=number)["comments"]
    page, main, head = f"{here.base}/pulls/{number}/changes", pull["main"], pull["head"]
    bases = merge_bases(here.folder, main, head) if head else []
    files, found = [], False
    if len(bases) == 1:
        threads, link = defaultdict(list), linker(here, [one["body"] for one in comments])
        for comment_ in comments:
            if comment_["path"] and comment_["commit"] == head:
                threads[comment_["path"].encode(), comment_["side"], comment_["line"]].append({
                    "id": f"c{comment_['id']}", "user": comment_["user"],
                    "time": moment(comment_["created"]),
                    "body": link(paragraphs(comment_["body"]))})
        for diff in web_read.changes(here.folder, bases[0], head):
            file, is_here = file_with_talk(page, diff, threads, wanted)
            files.append(file)
            found = found or is_here
    listed = files[: web_read.MAX_LISTED]
    values = {
        "message": refused[1], "page": f"{here.base}/pulls/{number}", "number": number,
        "title": shown(pull["title"]), "head": head,
        "nothing": None if files else (
            "The source branch was deleted: there is nothing to show." if head is None
            else "There are no changes." if len(bases) == 1
            else "These two branches can't be compared: they have no common start, or more "
                 "than one."),
        "files": listed, "left": len(files) - len(listed),
        "comment": again(comment),
    }
    return ("pull_changes.html", refused[0], values), found


def file_with_talk(page, diff, threads, wanted):
    """What the page says about one file, and whether the line `wanted` is in it."""
    try:
        path = diff.path.decode("utf-8")
    except UnicodeDecodeError:  # no comment can name it
        path = None
    file, found, lines = file_diff(diff), False, []
    address = f"{page}?path={quote(diff.path)}"
    for kind, old, new, text in file["lines"]:
        side, line = ("old", old) if kind == "-" else ("new", new)
        here = path is not None and line is not None and kind != "@"
        is_open = here and wanted == (diff.path, side.encode(), b"%d" % line)
        found = found or is_open
        said = []
        if here:  # an unchanged line has a number on both sides
            for key in {("old", old), ("new", new)}:
                said += threads.get((diff.path, *key), [])
        lines.append({
            "kind": kind, "old": old, "new": new, "text": text, "side": side, "line": line,
            "href": f"{address}&side={side}&line={line}#here" if here else None,
            "talk": said, "is_open": is_open,
        })
    return file | {"lines": lines, "raw": path}, found


# --- what the forms do ---------------------------------------------------------


def comment(here, request, form):
    number, body = number_of(request), typed_text(form, "body")
    place = [form.get(name, "") for name in ("path", "side", "line")]
    page = f"{here.base}/pulls/{number}"

    def add():
        require_text(body)
        spot = {}
        if any(place):
            if not all(place) or not re.fullmatch("[0-9]{1,9}", place[2], re.ASCII):
                raise HTTPException(422, "line: the file has no such line")
            spot = {"path": place[0], "side": place[1], "line": int(place[2])}
        return pulls.add_comment(
            *here.at, number=number, commit=form.get("commit", ""), body=body, **spot)

    refused, made = refusal(add)
    if not refused:
        return f"{page}/changes#c{made['id']}" if made["path"] else page
    if any(place) and refused[0] == 422:
        wanted = tuple(text.encode("utf-8", "replace") for text in place)
        answer, found = changes_page(here, number, wanted, refused, body)
        if found:
            return answer
    return show(here, request, refused, comment=body)  # the line is gone: keep the text


def review(here, request, form):
    number, body, verdict = number_of(request), typed_text(form, "body"), form.get("verdict", "")

    def add():
        if verdict == "request changes":  # nobody could act on it otherwise
            require_text(body)
        pulls.add_review(
            *here.at, number=number, commit=form.get("commit", ""), verdict=verdict, body=body)

    refused, _ = refusal(add)
    if refused:
        return show(here, request, refused, review=body, verdict=verdict)
    return f"{here.base}/pulls/{number}"


def merge(here, request, form):
    number = number_of(request)
    refused, _ = refusal(pulls.merge_pull, *here.at, number=number, head=form.get("head", ""))
    return show(here, request, refused) if refused else f"{here.base}/pulls/{number}"


def close(here, request, form):
    number = number_of(request)
    refused, _ = refusal(pulls.close_pull, *here.at, number=number)
    return show(here, request, refused) if refused else f"{here.base}/pulls/{number}"


# --- the rules for main --------------------------------------------------------


def rules(here, request):
    found = pulls.show_protection(*here.at)["protection"]
    now = found or {"approvals": 1, "checks": [], "up_to_date": False}
    return rules_page(
        here, (200, None), found is not None, str(now["approvals"]), "\n".join(now["checks"]),
        now["up_to_date"])


def rules_page(here, refused, protect, approvals, checks, up_to_date):
    return "rules.html", refused[0], {
        "message": refused[1], "main": shown(refs.read_head(here.folder)[0]), "protect": protect,
        "approvals": again(approvals), "checks": again(checks), "up_to_date": up_to_date,
    }


def save_rules(here, request, form):
    approvals, checks = form.get("approvals", ""), typed_text(form, "checks")
    protect, up_to_date = "protect" in form, "up_to_date" in form

    def save():
        wanted = None
        if protect:
            if not re.fullmatch("[0-9]{1,2}", approvals, re.ASCII):
                raise HTTPException(422, "approvals: 0 to 10")
            wanted = {
                "approvals": int(approvals), "up_to_date": up_to_date,
                "checks": [line.strip() for line in checks.split("\n") if line.strip()],
            }
        pulls.set_protection(*here.at, protection=wanted)

    refused, _ = refusal(save)
    if refused:
        return rules_page(here, refused, protect, approvals, checks, up_to_date)
    return here.base + "/rules"
