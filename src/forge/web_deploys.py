"""The pages of deployments.

Invariant: as in web_runs.py, every fact and every change goes through deploys.py. Logs, reasons
and what a deploy.yml holds come from strangers and go through `shown`. A form carries the
number of the deployment it showed, so nobody approves a release they haven't seen.

A page asks the browser to load it again only while something is queued or running, or
while the newest commit is on its way to be a release.
"""

from forge import deploys, web_read
from forge.storage import Rejected
from forge.web_pulls import moment
from forge.web_repo import shown
from forge.web_runs import COLOURS, REFRESH, lines, positive, took

REASONS = {
    "off": "deployment is turned off",
    "no room": "all ten places for repos on this server are taken",
    "not waiting": "this release doesn't wait for an approval any more: it was replaced, or "
                   "somebody else has decided",
    "busy": "another deployment is running or queued there: wait until it is done",
    "newer release": "a newer release is already there",
    "not the last": "there is a newer try of this release",
    "not possible": "this isn't possible: only what failed or was cancelled can be tried again, "
                    "and an environment can only go back to one of its last five releases",
}
BY = {"next": "approved by", "again": "tried again by", "rollback": "rolled back by"}


# --- helpers -------------------------------------------------------------------


def refusal(action, *args, **kwargs):
    """(None, what it gave), or ((code, text), None) if the page should say why not."""
    try:
        return None, action(*args, **kwargs)
    except Rejected as error:
        return (409, REASONS.get(error.reason, error.reason)), None


def about(here, one):
    # Whoever rejected it is already in the reason.
    by = one["user"] and not (one["kind"] == "next" and one["state"] == "cancelled")
    return {
        "href": f"{here.base}/deployments/{one['id']}", "number": one["number"],
        "short": one["commit"][:7], "stage": one["stage"], "state": one["state"],
        "reason": one["reason"] and shown(one["reason"]),
        "by": f"{BY[one['kind']]} {one['user']}" if by else None,
        "created": moment(one["created"]), "ended": moment(one["ended"]),
        "took": took(one["started"], one["ended"]),
        "approve": one.get("approve", False), "reject": one.get("reject", False),
    }


# --- the pages --------------------------------------------------------------------


def overview(here, request, refused=(200, None)):
    found = deploys.overview(*here.at)
    newest = found["newest"]
    if newest:
        newest = newest | {
            "commit": newest["commit"] and newest["commit"][:7],
            "error": newest["error"] and lines(newest["error"]),
        }
    values = {
        "message": refused[1], "newest": newest, "page": here.base + "/deployments",
        "repo_url": here.base,
        "places": [
            {
                "stage": place["stage"], "address": place["address"],
                "live": place["live"] and about(here, place["live"]),
                "going": [about(here, one) for one in place["going"]],
                "earlier": [(number, commit[:7]) for number, commit in place["earlier"]],
            }
            for place in found["places"]
        ],
        "waiting": [about(here, one) for one in found["waiting"]],
        "recent": [about(here, one) for one in found["recent"]],
        **{key: found[key] for key in ("is_on", "automatic", "admin", "nobody", "more")},
    }
    if found["busy"] and not refused[1]:
        values["headers"] = REFRESH
    return "deployments.html", refused[0], values


def show(here, request, refused=(200, None)):
    one = deploys.show(*here.at, number=positive(request.path_params["number"]))
    going = one["state"] in ("queued", "running")
    # As for runs: while the page reloads itself, only the tip of main is compared.
    if going:
        linked = deploys.newest(here.folder) == one["commit"]
    else:
        linked = web_read.reaches(here.folder, one["commit"])
    log = COLOURS.sub("", one["log"].decode("utf-8", "replace")).removesuffix("\n")
    values = about(here, one) | {
        "message": refused[1], "list": here.base + "/deployments",
        "commit_href": f"{here.base}/commits/{one['commit']}" if linked else None,
        "log": lines(log) if log else "", "again": one["again"], "nobody": one["nobody"],
        "tries": one["tries"],
    }
    if going and not refused[1]:
        values["headers"] = REFRESH
    return "deployment.html", refused[0], values


# --- the buttons ---------------------------------------------------------------------


def _decided(here, request, action, **what):
    """Back to the overview, which says why if it was refused."""
    refused, _ = refusal(action, *here.at, **what)
    return overview(here, request, refused) if refused else here.base + "/deployments"


def approve(here, request, form):
    return _decided(here, request, deploys.approve,
                    number=positive(request.path_params["number"]))


def reject(here, request, form):
    return _decided(here, request, deploys.reject,
                    number=positive(request.path_params["number"]))


def rollback(here, request, form):
    return _decided(here, request, deploys.rollback, stage=request.path_params["stage"],
                    release=positive(form.get("release", "")))


def settings(here, request, form):
    return _decided(here, request, deploys.save_settings, is_on="on" in form,
                    automatic="automatic" in form)


def again(here, request, form):
    refused, made = refusal(
        deploys.again, *here.at, number=positive(request.path_params["number"]))
    return show(here, request, refused) if refused else f"{here.base}/deployments/{made}"
