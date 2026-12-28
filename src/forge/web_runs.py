"""The pages of workflow runs ("Actions").

Invariant: as in web_pulls.py, every fact and every change goes through runs.py. Titles,
branches, steps, reasons and logs come from strangers and go through `shown`.

A page function gives (template, status, values); an action gives that too, or the address
to go to when it is done. A page of something unfinished asks the browser to load it again:
there is no script, and the answer to a refused form never does, or its reason would vanish.
"""

import re
from datetime import datetime

from forge import runs, web_read
from forge.storage import Rejected
from forge.web_pulls import moment
from forge.web_repo import parameters, shown
from forge.workflow import JOB_NAME
from tgit import refs

UNFINISHED = ("waiting", "queued", "running")
WAITING = ("waiting", "queued")
REFRESH = {"Refresh": "3"}  # seconds
COLOURS = re.compile(r"\x1b\[[0-9;:]*m")
REASONS = {
    "no branch": "this branch doesn't exist",
    "no workflow": "the branch has no workflow file of this name",
    "not manual": "the file on that branch can't be started by hand: it has no "
                  "workflow_dispatch, or it can't be used",
    "not finished": "this run is still going: wait for it, or cancel it",
    "newer run": "there is a newer run of this workflow for the same commit, and its result "
                 "is the one that counts",
    "nothing to run": "the workflow file couldn't be used, and the same commit has the same "
                      "error: push a fixed file",
    "finished": "this run is already finished",
}


# --- helpers -------------------------------------------------------------------


def refusal(action, *args, **kwargs):
    """(None, what it gave), or ((code, text), None) if the page should say why not."""
    try:
        return None, action(*args, **kwargs)
    except Rejected as error:
        return (409, REASONS.get(error.reason, error.reason)), None


def positive(text):
    """A number in an address or query (text or bytes), written in one way only; else 404."""
    if isinstance(text, bytes):
        text = text.decode("latin-1")
    if not re.fullmatch("[1-9][0-9]{0,8}", text):
        raise web_read.Missing("number")
    return int(text)


def lines(text):
    return "\n".join(shown(line.removesuffix("\r")) for line in text.split("\n"))


def took(started, ended):
    """How long, like "1 h 2 min 3 s", between two times of the database; None if unknown."""
    if not started or not ended:
        return None
    seconds = int(
        (datetime.fromisoformat(ended) - datetime.fromisoformat(started)).total_seconds())
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    parts = [(hours, "h"), (minutes, "min"), (seconds, "s")]
    return " ".join(f"{n} {unit}" for n, unit in parts if n) or "under 1 s"


def about(here, run):
    """What all three pages say about a run."""
    return {
        "number": run["number"], "href": f"{here.base}/runs/{run['number']}",
        "title": shown(run["title"]), "workflow": shown(run["workflow"]),
        "trigger": run["trigger"], "branch": shown(run["branch"]),
        "short": run["commit"][:7], "by": run["user"], "state": run["state"],
        "created": moment(run["created"]), "took": took(run["created"], run["ended"]),
    }


def job_about(run_page, job):
    return {
        "name": job["name"], "href": f"{run_page}/{job['name']}", "state": job["state"],
        "needs": [shown(name) for name in job["needs"]], "image": shown(job["image"]),
        "reason": job["reason"] and shown(job["reason"]),
        "started": moment(job["started"]) if job["state"] == "running" else None,
        "took": took(job["started"], job["ended"]),
    }


# --- the list, and the Run form ------------------------------------------------


def listing(here, request):
    before = parameters(request).get(b"before")
    before = None if before is None else positive(before)
    found = runs.list_runs(*here.at, before=before)
    page = here.base + "/runs"
    rows = [about(here, run) for run in found["runs"]]
    values = {
        "rows": rows,
        "new_url": page + "/new" if here.role != "read" else None,
        "nobody": not found["runner"]
        and runs.waits(*here.at, numbers=[row["number"] for row in rows]),
        "older": f"{page}?before={rows[-1]['number']}" if found["more"] else None,
        "newest": page if before else None,
    }
    if before is None and any(row["state"] in ("queued", "running") for row in rows):
        values["headers"] = REFRESH
    return "runs.html", 200, values


def new_form(here, request, refused=(200, None), workflow="", branch=""):
    """It never reloads itself, or it would forget what was chosen."""
    choice = runs.manual(*here.at)
    branch = branch or refs.read_head(here.folder)[0]
    return "run_new.html", refused[0], {
        "message": refused[1],
        "workflows": [
            (item["file"], f"{shown(item['title'])} ({shown(item['file'])})",
             item["file"] == workflow)
            for item in choice["workflows"]
        ],
        "branches": [(name, shown(name), name == branch) for name in choice["branches"]],
    }


def start(here, request, form):
    workflow, branch = form.get("workflow", ""), form.get("branch", "")
    refused, number = refusal(runs.start_run, *here.at, workflow=workflow, branch=branch)
    if refused:
        return new_form(here, request, refused, workflow, branch)
    return f"{here.base}/runs/{number}"


# --- one run, and one job --------------------------------------------------------


def show(here, request, refused=(200, None)):
    number = positive(request.path_params["number"])
    run = runs.show_run(*here.at, number=number)
    values = about(here, run)
    page = values["href"]
    going = run["state"] in ("queued", "running")
    # A commit that no branch reaches any more has no page of its own. While the page reloads
    # itself only the branch's tip is compared: reaches() can walk the whole history.
    if going:
        linked = refs.branches(here.folder).get(run["branch"]) == run["commit"]
    else:
        linked = web_read.reaches(here.folder, run["commit"])
    jobs = [job_about(page, job) for job in run["jobs"]]
    values |= {
        "message": refused[1], "list": here.base + "/runs",
        "commit_href": f"{here.base}/commits/{run['commit']}" if linked else None,
        "again_of": run["again_of"], "again_of_href": f"{here.base}/runs/{run['again_of']}",
        "error": run["error"] and lines(run["error"]), "jobs": jobs,
        "can_again": run["again"], "can_cancel": run["cancel"],
        "nobody": not run["runner"] and any(job["state"] in WAITING for job in jobs),
    }
    if going and not refused[1]:
        values["headers"] = REFRESH
    return "run.html", refused[0], values


def show_job(here, request):
    number, name = positive(request.path_params["number"]), request.path_params["job"]
    if not JOB_NAME.fullmatch(name):  # also what the database couldn't be asked about
        raise web_read.Missing("job")
    attempt = parameters(request).get(b"try")
    attempt = None if attempt is None else positive(attempt)
    found = runs.show_job(*here.at, number=number, job=name, attempt=attempt)
    job = found["job"]
    values = about(here, found["run"])
    page = f"{values['href']}/{name}"
    log = COLOURS.sub("", found["log"].decode("utf-8", "replace"))
    log = lines(log.removesuffix("\n")) if log else ""
    heard = job["state"] not in WAITING or runs.show_run(*here.at, number=number)["runner"]
    values |= {
        "message": None, "job": job_about(values["href"], job),
        "steps": [lines(step) for step in job["steps"]],
        "log": [(line.startswith("$ "), line) for line in log.split("\n")] if log else [],
        "left_out": found["left_out"], "nobody": not heard,
        "tries": [
            (n, page if n == job["tries"] else f"{page}?try={n}", n == found["try"])
            for n in range(1, job["tries"] + 1)
        ] if job["tries"] > 1 else [],
    }
    if job["state"] in UNFINISHED:
        values["headers"] = REFRESH
    return "job.html", 200, values


# --- the buttons ---------------------------------------------------------------


def run_again(here, request, form):
    number = positive(request.path_params["number"])
    refused, made = refusal(runs.run_again, *here.at, number=number)
    return show(here, request, refused) if refused else f"{here.base}/runs/{made}"


def cancel(here, request, form):
    number = positive(request.path_params["number"])
    refused, _ = refusal(runs.cancel_run, *here.at, number=number)
    return show(here, request, refused) if refused else f"{here.base}/runs/{number}"
