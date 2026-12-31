"""The file .tinyforge/deploy.yml: how a repo's app is started, or one sentence about what is
wrong with it (contract m8.md, section 3).

The invariant: the file is anyone's, and what it says ends up in a Dockerfile, in Docker's
arguments and in an address. So every value has a narrow form of its own, and what fits none
is a BadDeployFile. Nothing here can name a command for the build.
"""

import re

from forge import web_read, workflow
from forge.workflow import BadWorkflow

PATH = b".tinyforge/deploy.yml"
ENVIRONMENTS = ("dev", "qa", "uat", "prod")
MAX_LINE = 1000  # characters of the start command, and of a setting
MAX_SETTINGS = 50  # of one environment

IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,199}")
SMOKE = re.compile(r"/[!-~]{0,199}")  # what may stand in an address: no space, no line end
SETTING = re.compile(r"(?!TINYFORGE_)[A-Z][A-Z0-9_]{0,49}")


class BadDeployFile(Exception):
    """A file that can't be used; str(error) is the sentence for the page."""


def _line(value, place):
    """Text without line ends or other control characters, at most MAX_LINE long."""
    if not isinstance(value, str) or len(value) > MAX_LINE or (value and not value.isprintable()):
        raise BadDeployFile(
            f"{place}: must be one line of at most {MAX_LINE} characters, none of them invisible")
    return value


def _port(text):
    if re.fullmatch("[1-9][0-9]{3,4}", text) and 1024 <= int(text) <= 65535:
        return int(text)
    raise BadDeployFile("port: must be a number from 1024 to 65535")


def _settings(value):
    """{environment: {name: text}} with only the environments that the file names."""
    found = {}
    for stage, given in workflow._empty(value, "settings", ENVIRONMENTS).items():
        place = f"settings.{stage}"
        given = workflow._empty(given, place, None)
        if len(given) > MAX_SETTINGS:
            raise BadDeployFile(f"{place}: has more than {MAX_SETTINGS} settings")
        for name in given:
            if name == "PORT" or not SETTING.fullmatch(name):
                raise BadDeployFile(
                    f"{place}: {workflow._quote(name)} can't be used as a name (capital letters, "
                    "digits and _, at most 50; not PORT, nothing with TINYFORGE_ in front)")
        found[stage] = {name: _line(text, f"{place}.{name}") for name, text in given.items()}
    return found


def _read(data):
    needed = ("image", "start", "port", "smoke")
    top = workflow._mapping(workflow._parse(data), "the file", (*needed, "settings"))
    image, start, port, smoke = (workflow._text(top.get(key), key) for key in needed)
    if not IMAGE.fullmatch(image):
        raise BadDeployFile("image: must be the name of an image, like python:3.13-slim")
    if not _line(start, "start").strip():
        raise BadDeployFile("start: must be a command")
    if not SMOKE.fullmatch(smoke):
        raise BadDeployFile(
            "smoke: must be a path like /health, at most 200 characters without spaces")
    return {"image": image, "start": start, "port": _port(port), "smoke": smoke,
            "settings": _settings(top.get("settings", ""))}


def read(data):
    """What the bytes of the file say, as it is saved in `releases.config`."""
    try:
        return _read(data)
    except BadWorkflow as error:  # the strict reader is shared with the workflow files
        raise BadDeployFile(str(error)) from None


def find(repo, commit):
    """What the file of this commit says, None if it has none, or BadDeployFile."""
    try:
        found = web_read.look(repo, commit, PATH)
    except web_read.Missing:
        return None
    if not isinstance(found, web_read.Entry):
        raise BadDeployFile("deploy.yml is a folder, not a file")
    data = workflow._content(repo, found.oid)
    if isinstance(data, BadWorkflow):  # too large, or not readable
        raise BadDeployFile(str(data))
    return read(data)
