"""The pages of issues (m9-issues.md, section 6).

Invariant: as in web_pulls.py, every fact and every change goes through issues.py, which checks
role and limits itself. Texts come from strangers: they go through `paragraphs`, and a link in
one is a part of its own, never HTML put together here.
"""

from forge import issues
from forge.web_pulls import (
    again, linker, may_write, moment, number_of, paragraphs, refusal, require_text, shown,
    typed_text, which)

STATES = ("open", "closed", "all")
SAID = {"comment": "commented", "close": "closed it", "reopen": "opened it again"}


def listing(here, request):
    state, before = which(request, STATES)
    found = issues.list_issues(*here.at, state=state, before=before)
    page = here.base + "/issues"
    rows = [
        {
            "href": f"{page}/{issue['number']}", "number": issue["number"],
            "title": shown(issue["title"]), "author": issue["author"], "state": issue["state"],
            "opened": moment(issue["opened"]),
        }
        for issue in found["issues"]
    ]
    return "issues.html", 200, {
        "states": [(name, f"{page}?state={name}", name == state) for name in STATES],
        "state": state, "rows": rows, "new_url": page + "/new",
        "older": f"{page}?state={state}&before={rows[-1]['number']}" if found["more"] else None,
        "newest": f"{page}?state={state}" if before else None,
    }


def new_form(here, request, refused=(200, None), title="", body=""):
    return "issue_new.html", refused[0], {
        "message": refused[1], "title": again(title), "body": again(body)}


def open_new(here, request, form):
    sent = {name: typed_text(form, name) for name in ("title", "body")}
    refused, made = refusal(issues.open_issue, *here.at, **sent)
    if refused:
        return new_form(here, request, refused, **sent)
    return f"{here.base}/issues/{made['number']}"


def show(here, request, refused=(200, None), comment=""):
    """One issue. After a refusal: as it is now, with the reason and what was typed."""
    number = number_of(request)
    issue = issues.show_issue(*here.at, number=number)
    link = linker(here, [issue["body"], *(note["body"] for note in issue["notes"])])
    pulls = here.base + "/pulls"
    may_change = may_write(here) or issue["author"] == here.user.name
    return "issue.html", refused[0], {
        "message": refused[1], "page": f"{here.base}/issues/{number}", "number": number,
        "title": shown(issue["title"]), "body": link(paragraphs(issue["body"])),
        "state": issue["state"], "author": issue["author"], "opened": moment(issue["opened"]),
        "pulls": [
            pull | {"title": shown(pull["title"]), "href": f"{pulls}/{pull['number']}"}
            for pull in issue["pulls"]
        ],
        "notes": [
            {
                "id": f"n{note['id']}", "user": note["user"], "said": SAID[note["kind"]],
                "pull": note["pull"], "href": f"{pulls}/{note['pull']}",
                "time": moment(note["created"]), "body": link(paragraphs(note["body"])),
            }
            for note in issue["notes"]
        ],
        "more": issue["more"], "may_change": may_change, "comment": again(comment),
    }


def _done(here, request, action, typed="", **sent):
    """Back to the issue, which says why if it was refused."""
    number = number_of(request)
    refused, _ = refusal(action, *here.at, number=number, **sent)
    return show(here, request, refused, typed) if refused else f"{here.base}/issues/{number}"


def comment(here, request, form):
    def add(*at, number, body):
        require_text(body)
        issues.add_comment(*at, number=number, body=body)

    body = typed_text(form, "body")
    return _done(here, request, add, body, body=body)


def close(here, request, form):
    return _done(here, request, issues.close_issue)


def reopen(here, request, form):
    return _done(here, request, issues.reopen_issue)
