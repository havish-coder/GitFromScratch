"""Talking to a Forge server: addresses, stored tokens and HTTP.

Nothing a server sends is trusted: sizes are limited, types and hashes are checked, texts
are shown without control characters, and no redirect is followed. A token goes only into
the Authorization header, only to the address it was stored for. Every failure of a request
is a TgitError.
"""

import http.client
import json
import os
import re
import unicodedata
from collections import namedtuple
from pathlib import Path

from tgit.repo import TgitError, locked, read_file

CONNECT_TIMEOUT = 10  # seconds
ANSWER_TIMEOUT = 600  # seconds without a byte: a big first push keeps the server busy
JSON_LIMIT = 16 * 1024 * 1024  # bytes of an answer that is JSON
ERROR_LIMIT = 64 * 1024
HOST = r"(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9._-]+)(?::([0-9]{1,5}))?"
NAME = r"[a-z0-9](?:[a-z0-9._-]{0,37}?[a-z0-9])??"  # of a user or repo, as the server allows
NAME_LIMIT = 200  # characters of a branch name; the server refuses longer ones
TOKEN = "[!-~]{1,1024}"  # visible ASCII: nothing that could end a header line
BROKEN = (OSError, http.client.HTTPException, ValueError)  # ValueError: a bad chunk length

# What `GET refs` answered: the server's default branch and {branch: commit hash}.
Refs = namedtuple("Refs", "head branches")


class Refused(TgitError):
    """The server answered 409: what was asked no longer fits its branches."""

    def __init__(self, reason, text):
        super().__init__(f"the server refused: {text or reason}")
        self.reason = reason


def visible(text):
    """`text` without control characters and other invisible ones."""
    return "".join(c for c in text if unicodedata.category(c)[0] != "C")


def shown(text):
    """A text from outside, safe to print: only what is visible, at most 200 long."""
    return visible(text)[:200]


# --- addresses -----------------------------------------------------------------


def _address(scheme, host, port):
    """(scheme, host, port, "scheme://host:port"), lower case, the port always there."""
    scheme, host = scheme.lower(), host.lower()
    port = int(port) if port else (443 if scheme == "https" else 80)
    if not 0 < port < 65536:
        raise TgitError(f"not a port: {port}")
    return scheme, host, port, f"{scheme}://{host}:{port}"


def server_address(text):
    """The parts of `http[s]://host[:port]`, as `tgit login` takes it."""
    match = re.fullmatch(rf"(?i:(https?))://{HOST}/?", text)
    if not match:
        raise TgitError("a server is named http://host[:port] or https://host[:port]")
    return _address(*match.groups())


# --- tokens --------------------------------------------------------------------


def _credentials_path():
    home = os.environ.get("TINYFORGE_HOME") or Path.home() / ".tinyforge"
    return Path(home) / "credentials.json"


def _credentials():
    path = _credentials_path()
    try:
        data = read_file(path)
    except FileNotFoundError:
        return {}
    try:
        found = json.loads(data)
    except (ValueError, RecursionError):
        found = None
    if not isinstance(found, dict):
        raise TgitError(f"not a credentials file: {path}")
    return found


def store_token(address, name, token):
    """Keep `token` for `address`; the other servers' entries stay."""
    path = _credentials_path()
    with locked(path) as replace:
        entries = _credentials()
        entries[address] = {"name": name, "token": token}
        replace(json.dumps(entries, indent=2).encode() + b"\n")


def _stored_token(address):
    entry = _credentials().get(address)
    token = entry.get("token") if isinstance(entry, dict) else None
    if not isinstance(token, str) or not re.fullmatch(TOKEN, token):
        raise TgitError(f"not logged in: run `tgit login {address}`")
    return token


# --- requests ------------------------------------------------------------------


class Server:
    """One server, and for `repo` also one repository on it."""

    def __init__(self, parts, url, path=None, token=None):
        self.scheme, self.host, self.port, self.address = parts
        self.url, self.path, self.token = url, path, token
        # Never shown, even if the server says them. Compared in the form that is printed.
        self.secrets = [token] if token else []
        self.pushing = False

    @classmethod
    def repo(cls, url, offline=False):
        """The repository a remote URL names. Sends nothing, but needs a stored token unless
        `offline`."""
        match = re.fullmatch(rf"(?i:(https?))://{HOST}/({NAME})/({NAME})(?:\.git)?/?", url)
        if not match:
            # What stands around these may be a password or a token, so it is never repeated.
            what = "this URL" if re.search("[@?#]", url) else f"'{shown(url)}'"
            raise TgitError(f"{what} is not a repository: http[s]://host[:port]/<owner>/<repo>")
        parts = _address(match[1], match[2], match[3])
        token = None if offline else _stored_token(parts[3])
        server = cls(parts, url, f"/api/repos/{match[4]}/{match[5]}", token)
        server.name = match[5]
        server.display = url.rstrip("/").removesuffix(".git")  # as Git prints it
        return server

    def _exchange(self, method, path, body, use):
        """Send one request and return use(response, sent) of a 200 answer.

        `body` is bytes or an iterator of pieces, which is sent chunked. `sent` says whether
        all of it left. A server may answer early and close: then the answer is still read.
        """
        secure = self.scheme == "https"
        kind = http.client.HTTPSConnection if secure else http.client.HTTPConnection
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        connection = kind(self.host.strip("[]"), self.port, timeout=CONNECT_TIMEOUT)
        try:
            try:
                connection.connect()
            except (OSError, UnicodeError) as e:
                raise TgitError(f"unable to access '{self.url}': {e}") from None
            connection.sock.settimeout(ANSWER_TIMEOUT)
            sent = True
            try:
                connection.request(method, path, body, headers)
            except OSError:
                sent = False
            try:
                response = connection.getresponse()
            except BROKEN:
                raise self._lost(sent) from None
            if response.status != 200:
                raise self._refusal(response)
            return use(response, sent)
        finally:
            connection.close()

    def _lost(self, sent):
        again = "run the same command again"
        if sent and self.pushing:
            return TgitError(
                f"the connection to '{self.url}' broke after everything was sent: the push "
                f"may have arrived; {again}"
            )
        return TgitError(f"the connection to '{self.url}' broke: {again}")

    def _pieces(self, response, limit, sent):
        """Yield the body, at most `limit` bytes. With read1, because read() trusts the size
        that a chunk claims, and a negative one means "all there is"."""
        size = 0
        try:
            while piece := response.read1(65536):
                size += len(piece)
                if size > limit:
                    raise TgitError("the server's answer is too large")
                yield piece
        except BROKEN:
            raise self._lost(sent) from None
        if response.length:  # read1 doesn't complain about a short body
            raise self._lost(sent)

    def _clean(self, text):
        """`text` from the server, safe to print: `shown`, and without our secrets."""
        text = visible(text)
        for secret in self.secrets:
            text = text.replace(secret, "***")
        return shown(text)

    def _refusal(self, response):
        """The TgitError for an answer that isn't 200."""
        status = response.status
        if 300 <= status < 400:
            return TgitError(f"the server answered with a redirect ({status}): not followed")
        try:
            answer = json.loads(b"".join(self._pieces(response, ERROR_LIMIT, True)))
        except (ValueError, RecursionError, TgitError):
            answer = None
        answer = answer if isinstance(answer, dict) else {}
        text, reason = (
            self._clean(value) if isinstance(value, str) else ""
            for value in (answer.get("error"), answer.get("reason"))
        )
        text = text or "no reason given"
        if status == 401:
            if not self.token:
                return TgitError(text)
            return TgitError(f"{text}: run `tgit login {self.address}` again")
        if status == 404:
            return TgitError(f"repository '{self.url}' not found")
        if status == 409:
            return Refused(reason, text)
        if status == 503:
            return TgitError(text if "try again" in text else f"{text} (try again)")
        if status in (403, 413, 422):
            return TgitError(text)
        return TgitError(f"the server answered {status}: {text}")

    def _json(self, method, path, body):
        """The answer to a request, which must be a JSON object."""

        def use(response, sent):
            data = b"".join(self._pieces(response, JSON_LIMIT, sent))
            try:
                answer = json.loads(data)
            except (ValueError, RecursionError):
                answer = None
            if not isinstance(answer, dict):
                raise self._lost(sent) if self.pushing else self._wrong()
            return answer

        return self._exchange(method, path, body, use)

    def _wrong(self):
        return TgitError(f"the answer from '{self.url}' is not what a Forge server sends")

    def login(self, name, password):
        """A new token for this account."""
        self.secrets = [visible(password)] if visible(password) else []
        body = json.dumps({"name": name, "password": password}).encode()
        token = self._json("POST", "/api/login", body).get("token")
        if not isinstance(token, str) or not re.fullmatch(TOKEN, token):
            raise self._wrong()
        return token

    def refs(self):
        answer = self._json("GET", f"{self.path}/refs", None)
        head, branches = answer.get("head"), answer.get("branches")
        if not isinstance(head, str) or not isinstance(branches, dict):
            raise self._wrong()
        for name in (head, *branches):
            if len(name) > NAME_LIMIT or any(s in visible(name) for s in self.secrets):
                raise self._wrong()
        for oid in branches.values():
            if not isinstance(oid, str) or not re.fullmatch("[0-9a-f]{40}", oid):
                raise self._wrong()
        return Refs(head, dict(sorted(branches.items())))

    def fetch(self, wants, haves, file, limit):
        """Write the object stream for `wants` into `file`, at most `limit` bytes."""

        def use(response, sent):
            for piece in self._pieces(response, limit, sent):
                file.write(piece)

        body = json.dumps({"want": wants, "have": haves}).encode()
        self._exchange("POST", f"{self.path}/fetch", body, use)

    def push(self, command, stream):
        """Send `command` as one line, then the pieces of `stream`."""

        def body():
            yield json.dumps(command).encode() + b"\n"
            try:
                yield from stream
            except OSError as e:  # our disk, not the connection
                raise TgitError(f"cannot read the objects to send: {e}") from e

        self.pushing = True
        try:
            answer = self._json("POST", f"{self.path}/push", body())
        finally:
            self.pushing = False
        if any(answer.get(key, "") != command[key] for key in ("branch", "new")):
            raise self._wrong()
