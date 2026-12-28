"""The runner's side of the HTTP protocol (M7 contract, section 6).

Invariant: a call ends in one of three ways: an answer, Stop (the job isn't ours any more), or
an error. Unreachable is the only one worth sending again, and every request is safe to resend.
"""

import http.client
import json
import shutil
import urllib.error
import urllib.request

TIMEOUT = 30  # seconds without a byte from the server
# No proxy: the address in the settings is where the token goes, and nowhere else.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Stop(Exception):
    """409: forget the job."""


class Unreachable(Exception):
    """No answer, or a server that is broken for now."""


class Rejected(Exception):
    """The server answered, and said no: sending the same again won't help."""

    def __init__(self, status, reason):
        super().__init__(f"the server said {status}: {reason}")
        self.status, self.reason = status, reason


def _detail(error):
    try:
        return str(json.loads(error.read())["error"])
    except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError):
        return str(error.reason)


class Client:
    def __init__(self, url, token):
        self.url = url.rstrip("/")
        self.token = token

    def _send(self, method, path, read, job=None, body=None, kind=None):
        """`read(response)` runs inside the `try`: a reply that breaks off is no answer too."""
        headers = {"Authorization": f"Bearer {self.token}"}
        if job:
            headers["Job-Key"] = job["key"]
        if kind:
            headers["Content-Type"] = kind
        request = urllib.request.Request(self.url + path, data=body, headers=headers, method=method)
        try:
            with OPENER.open(request, timeout=TIMEOUT) as response:
                return read(response)
        except urllib.error.HTTPError as error:  # first: it is also an OSError
            with error:
                if error.code == 409:
                    raise Stop from None
                if error.code >= 500:
                    raise Unreachable(f"the server said {error.code}") from None
                raise Rejected(error.code, _detail(error)) from None
        except (OSError, http.client.HTTPException, ValueError) as error:
            raise Unreachable(type(error).__name__) from None

    def take(self):
        """The next job as a dict, or None."""
        def read(response):
            return None if response.status == 204 else json.loads(response.read())

        return self._send("POST", "/api/runner/take", read)

    def files(self, job, to):
        """Fill the open file `to` with the tar. It holds all of it, or this raises."""
        def read(response):
            to.seek(0)
            to.truncate()
            shutil.copyfileobj(response, to)
            if response.length:  # read(n) ends quietly when the connection closes too early
                raise http.client.IncompleteRead(b"", response.length)

        self._send("GET", f"/api/runner/jobs/{job['id']}/files", read, job)

    def log(self, job, start, data):
        """Send the bytes at position `start`; the answer is how many the server has."""
        return self._send(
            "POST", f"/api/runner/jobs/{job['id']}/log?start={start}",
            lambda response: json.loads(response.read())["size"],
            job, data, "application/octet-stream",
        )

    def finish(self, job, state, reason):
        body = json.dumps({"state": state, "reason": reason}).encode()
        self._send("POST", f"/api/runner/jobs/{job['id']}/finish", lambda response: None,
                   job, body, "application/json")
