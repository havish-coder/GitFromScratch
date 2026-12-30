"""The workflow file: bytes in, a Workflow or one sentence about what is wrong out.

The invariant: the file is anyone's, so only what the contract names is accepted. Every
value is text (YAML would read `on` as true and 3.10 as 3.1), nothing can refer to
anything else (no anchors or aliases), and size and depth are limited before they cost
much. So a bad file is always a BadWorkflow, never another error.
"""

import json
import re
from collections import namedtuple

import yaml

from forge import cron, web_read
from tgit.objects import read_blob
from tgit.repo import TgitError

FOLDER = b".tinyforge/workflows"
MAX_BYTES = 64 * 1024  # of one file
MAX_FILES = 20
MAX_JOBS = 20
MAX_STEPS = 50
MAX_RUN = 16 * 1024  # bytes of one command
MAX_DEPTH = 10  # a valid file needs 6: top, jobs, job, steps, step, run

FILE_NAME = re.compile(r"[A-Za-z0-9._-]{1,40}\.yml")
JOB_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,49}")


class BadWorkflow(Exception):
    """A file that can't be used; str(error) is the sentence for the page."""


Workflow = namedtuple("Workflow", "title push pull_request crons manual jobs")
Job = namedtuple("Job", "name image needs steps")


# --- YAML ------------------------------------------------------------------------


class _Strict(yaml.BaseLoader):
    """YAML where everything is text, a list or a mapping, and written out in full.

    PyYAML builds nested nodes by recursion, so the depth is counted while composing:
    deeper than MAX_DEPTH is refused long before Python's own limit.
    """

    depth = 0

    def compose_node(self, parent, index):
        event = self.peek_event()
        line = event.start_mark.line + 1
        if isinstance(event, yaml.AliasEvent):  # most likely a pattern such as *-fix
            raise BadWorkflow(f"line {line}: anchors, aliases and tags are not allowed; "
                              + _quote_hint("*" + event.anchor))
        if (event.anchor is not None
                or getattr(event, "tag", None) is not None):
            raise BadWorkflow(f"line {line}: anchors, aliases and tags are not allowed")
        if self.depth >= MAX_DEPTH:
            raise BadWorkflow(f"line {line}: nested too deeply")
        self.depth += 1
        node = super().compose_node(parent, index)
        self.depth -= 1
        # An escape such as "\0" or "\ud800" makes text that the database can't store.
        if isinstance(node, yaml.ScalarNode) and re.search("[\0\ud800-\udfff]", node.value):
            raise BadWorkflow(f"line {line}: text holds a character that is not allowed")
        return node

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key, _ in node.value:
            line = key.start_mark.line + 1
            if not isinstance(key, yaml.ScalarNode):
                raise BadWorkflow(f"line {line}: a key must be text")
            if key.value in seen:
                raise BadWorkflow(f"line {line}: the key {_quote(key.value)} is there twice")
            seen.add(key.value)
        return super().construct_mapping(node, deep)


def _quote_hint(value):
    return f"a * at the start needs quotes: put {_quote(value)} in quotes"


def _parse(data):
    if len(data) > MAX_BYTES:
        raise BadWorkflow("the file is larger than 64 KiB")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise BadWorkflow("the file is not UTF-8 text") from None
    try:
        return yaml.load(text, _Strict)  # refuses a second document
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f"line {mark.line + 1}: " if mark else ""
        problem = getattr(e, "problem", None) or " ".join(str(e).split())
        if getattr(e, "context", None) == "while scanning an alias":
            # The value as written: up to the end of the line, a bracket or a comment.
            rest = text[e.context_mark.index:].split("\n")[0]
            problem = _quote_hint(re.split(r"[\]}#]|,\s", rest)[0].strip())
        raise BadWorkflow(f"{where}not valid YAML: {problem}") from None
    except (ValueError, OverflowError):  # PyYAML lets these out, for an escape past Unicode
        raise BadWorkflow("not valid YAML: a number or escape is out of range") from None


# --- the parts of a file ---------------------------------------------------------


def _quote(text):
    return json.dumps(text, ensure_ascii=False)  # also keeps the message on one line


def _mapping(value, place, known=None):
    """`value` as a mapping with no other keys than `known`."""
    if not isinstance(value, dict):
        raise BadWorkflow(f"{place}: must be a mapping of keys and values")
    for key in value:
        if known is not None and key not in known:
            raise BadWorkflow(f"{place}: unknown key {_quote(key)}")
    return value


def _empty(value, place, known=()):
    """A key that may have nothing after it: text "" or a mapping of `known` keys."""
    return {} if value == "" else _mapping(value, place, known)


def _list(value, place, most=None):
    """A list that isn't empty and has at most `most` items."""
    if not isinstance(value, list) or not value:
        raise BadWorkflow(f"{place}: must be a list with at least one item")
    if most and len(value) > most:
        raise BadWorkflow(f"{place}: has more than {most} items")
    return value


def _text(value, place):
    if not isinstance(value, str) or not value:
        raise BadWorkflow(f"{place}: must be text, and not empty")
    return value


def _names(value, place):
    """A list of texts, or one text."""
    items = [value] if isinstance(value, str) and value else _list(value, place)
    return [_text(item, f"{place}[{n}]") for n, item in enumerate(items, 1)]


def _title(value):
    title = _text(value, "name")
    if len(title) > 100 or title.splitlines() != [title]:
        raise BadWorkflow("name: must be 1 to 100 characters on one line")
    return title


def _triggers(value):
    """(push, pull_request, crons, manual) of the key `on`."""
    if isinstance(value, (str, list)):  # `on: push` and `on: [push]`
        first = value if isinstance(value, str) else (value or [""])[0]
        if first not in ("pull_request", "schedule", "workflow_dispatch"):
            first = "push"
        raise BadWorkflow(f'on: must be a mapping: write "on:" with "{first}:" below it')
    on = _mapping(value, "on", ("push", "pull_request", "schedule", "workflow_dispatch"))
    if not on:
        raise BadWorkflow("on: needs at least one trigger")
    push = None
    if "push" in on:
        found = _empty(on["push"], "on.push", ("branches",))
        push = ()
        if "branches" in found:
            push = tuple(_names(found["branches"], "on.push.branches"))
    for name in ("pull_request", "workflow_dispatch"):
        if name in on:
            _empty(on[name], f"on.{name}")
    crons = []
    if "schedule" in on:
        for n, item in enumerate(_list(on["schedule"], "on.schedule"), 1):
            place = f"on.schedule[{n}]"
            item = _mapping(item, place, ("cron",))
            line = _text(item.get("cron"), f"{place}.cron")
            try:
                cron.check(line)
            except ValueError as e:
                raise BadWorkflow(f"{place}.cron: {e}") from None
            crons.append(line)
    return push, "pull_request" in on, tuple(crons), "workflow_dispatch" in on


def _job(name, value):
    if not JOB_NAME.fullmatch(name):
        raise BadWorkflow(f"jobs: {_quote(name)} is not a job name (a letter or _ first, "
                          "then letters, digits, _ or -, at most 50)")
    place = f"jobs.{name}"
    body = _mapping(value, place, ("image", "needs", "steps"))
    image = _text(body.get("image"), f"{place}.image")
    needs = _names(body["needs"], f"{place}.needs") if "needs" in body else []
    steps = []
    for n, step in enumerate(_list(body.get("steps"), f"{place}.steps", MAX_STEPS), 1):
        at = f"{place}.steps[{n}]"
        run = _text(_mapping(step, at, ("run",)).get("run"), f"{at}.run")
        if len(run.encode()) > MAX_RUN:
            raise BadWorkflow(f"{at}.run: is longer than 16 KiB")
        steps.append(run)
    return Job(name, image, tuple(needs), tuple(steps))


def _in_order(jobs):
    """The jobs, each after those it needs, otherwise as written.

    Takes every job whose needs are all placed, and repeats; if a round places none, what
    is left waits for itself. At most 20 jobs, so the rounds cost nothing to speak of.
    """
    names = {job.name for job in jobs}
    for job in jobs:
        for need in job.needs:
            if need not in names:
                raise BadWorkflow(f"jobs.{job.name}.needs: there is no job {_quote(need)}")
        if len(set(job.needs)) < len(job.needs):
            raise BadWorkflow(f"jobs.{job.name}.needs: names a job twice")
    placed, order, left = set(), [], jobs
    while left:
        ready = [job for job in left if placed.issuperset(job.needs)]
        if not ready:
            waiting = ", ".join(job.name for job in left)
            raise BadWorkflow(f"jobs: needs go in a circle, so these can never start: {waiting}")
        order += ready
        placed.update(job.name for job in ready)
        left = [job for job in left if job.name not in placed]
    return tuple(order)


def read(data, file):
    """The Workflow in the bytes `data` of the file named `file`, or BadWorkflow."""
    top = _mapping(_parse(data), "the file", ("name", "on", "jobs"))
    for key in ("on", "jobs"):
        if key not in top:
            raise BadWorkflow(f"the file: the key {_quote(key)} is missing")
    title = _title(top["name"]) if "name" in top else file
    triggers = _triggers(top["on"])
    jobs = _mapping(top["jobs"], "jobs")
    if not 1 <= len(jobs) <= MAX_JOBS:
        raise BadWorkflow(f"jobs: there must be 1 to {MAX_JOBS} of them")
    return Workflow(title, *triggers, _in_order([_job(*item) for item in jobs.items()]))


# --- which runs ------------------------------------------------------------------


def _fits(pattern, branch):
    """`**` stands for any characters, `*` for any but "/"; every other one only for itself.

    No regex: the pattern is anyone's, and many stars could make one backtrack for ages.
    `reached` holds each length of the beginning of `branch` that the pattern read so far
    can cover, so each part of the pattern is one pass and nothing is tried twice.
    """
    parts = re.findall(r"\*+|[^*]", pattern)  # a run of two or more stars is one `**`
    if sum(part[0] != "*" for part in parts) > len(branch):
        return False  # so at most about 2 * len(branch) passes follow
    reached = {0}
    for part in parts:
        if part[0] != "*":
            reached = {n + 1 for n in reached if branch[n:n + 1] == part}
        else:
            grown = set()
            for n in range(len(branch) + 1):
                if n in reached or (n - 1 in grown and (len(part) > 1 or branch[n - 1] != "/")):
                    grown.add(n)
            reached = grown
        if not reached:
            return False
    return len(branch) in reached


def matches(workflow, trigger, branch):
    """Whether this event starts the workflow. Only a push looks at the branch."""
    if trigger == "push":
        patterns = workflow.push
        return patterns is not None and (
            not patterns or any(_fits(pattern, branch) for pattern in patterns))
    return {"pull request": workflow.pull_request, "schedule": bool(workflow.crons),
            "manual": workflow.manual}[trigger]


# --- the files of a commit -------------------------------------------------------


def _content(repo, oid):
    try:
        if web_read.blob_size(repo, oid) > MAX_BYTES:
            return BadWorkflow("the file is larger than 64 KiB")
        return read_blob(repo, oid)
    except TgitError:  # such as an entry that names another repo's commit
        return BadWorkflow("not a file that can be read")


def files(repo, commit):
    """{file name: its bytes, or a BadWorkflow} of the workflow folder of `commit`, sorted.
    A large file is refused by the size in its header, so it is never unpacked."""
    try:
        found = web_read.look(repo, commit, FOLDER)
    except web_read.Missing:
        return {}
    if isinstance(found, web_read.Entry):  # `workflows` is itself a file
        return {}
    named = sorted((e.name.decode(errors="replace"), e.oid) for e in found if not e.is_folder)
    result = {}
    for index, (name, oid) in enumerate(named):
        if index >= MAX_FILES:
            result[name] = BadWorkflow(f"more than {MAX_FILES} workflow files")
        elif not FILE_NAME.fullmatch(name):
            result[name] = BadWorkflow(
                "a workflow file is named like ci.yml: at most 40 letters, digits, . _ or -, "
                "then .yml")
        else:
            result[name] = _content(repo, oid)
    return result


def read_all(repo, commit):
    """{file name: its Workflow or BadWorkflow} of a commit."""
    found = files(repo, commit)
    for name, data in found.items():
        if isinstance(data, bytes):
            try:
                found[name] = read(data, name)
            except BadWorkflow as bad:
                found[name] = bad
    return found
