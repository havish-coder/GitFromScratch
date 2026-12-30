"""The deployer's side of the HTTP protocol (m8.md, section 5).

The runner's client with other paths, so the same three endings: an answer, Stop, or an error of
which only Unreachable is worth sending again.
"""

import http.client
import json
import shutil

from runner import client


class Client(client.Client):
    def _task(self, method, task, what, read=lambda response: None, body=None, kind=None):
        path = f"/api/deployer/tasks/{task['id']}/{what}"
        return self._send(method, path, read, task, body, kind)

    def take(self):
        """The next task as a dict, or None."""
        return self._send("POST", "/api/deployer/take", lambda response: None
                          if response.status == 204 else json.loads(response.read()))

    def files(self, task, to):
        """Fill the open file `to` with the tar. It holds all of it, or this raises."""
        def read(response):
            to.seek(0)
            to.truncate()
            shutil.copyfileobj(response, to)
            if response.length:  # read(n) ends quietly when the connection closes too early
                raise http.client.IncompleteRead(b"", response.length)

        self._task("GET", task, "files", read)

    def alive(self, task, log):
        self._task("POST", task, "alive", body=log, kind="application/octet-stream")

    def finish(self, task, state, reason, image=None):
        body = json.dumps({"state": state, "reason": reason, "image": image}).encode()
        self._task("POST", task, "finish", body=body, kind="application/json")

    def state(self):
        return self._send("GET", "/api/deployer/state",
                          lambda response: json.loads(response.read()))
