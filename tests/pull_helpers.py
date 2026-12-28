"""What the tests of pull requests share: a shop with people, branches and a small client.

`plain(n)` is a file of 20 lines; `plain(l3=b"x")` has another line 3.
"""

import pytest


def plain(**changes):
    return b"".join(changes.get(f"l{n}", b"line %d" % n) + b"\n" for n in range(20))


class Team:
    """ada owns the repo, bob and dan write, rita reads, amy is admin, sam is a stranger."""

    ROLES = {"bob": "write", "dan": "write", "rita": "read", "amy": "admin", "sam": None}

    def __init__(self, shop):
        self.shop, self.server, self.pool = shop, shop.server, shop.server.pool
        self.token = {name: shop.member(name, role) for name, role in self.ROLES.items()}
        self.token["ada"] = shop.ada
        self.base = shop.commit({"f": plain(), "g": b"g\n"}, message="base")
        self.main = self.base
        self.pushed(shop.push(self.base))

    @staticmethod
    def pushed(reply):
        assert reply.status == 200, reply.body

    def branch(self, name, files, *parents, old=None, message="work", force=False):
        """Push a commit to a branch and return its hash."""
        oid = self.shop.commit(files, *(parents or [self.base]), message=message)
        self.pushed(self.shop.push(oid, old, name, force))
        return oid

    def on_main(self, files, message="on main"):
        for path in (self.shop.folder / "objects").glob("??/*"):  # merges made by the server
            mine = self.shop.local / "objects" / path.parent.name / path.name
            if not mine.exists():
                mine.parent.mkdir(exist_ok=True)
                mine.write_bytes(path.read_bytes())
        self.main = self.branch("main", files, self.main, old=self.main, message=message)
        return self.main

    def ask(self, who, method, path, json=None):
        return self.server.request(method, self.shop.path + path, json=json, token=self.token[who])

    def ok(self, who, method, path, json=None):
        reply = self.ask(who, method, path, json)
        assert reply.status in (200, 201, 204), (reply.status, reply.body)
        return reply.json

    def open(self, source="story-a", who="bob", title="Story A", body=""):
        return self.ok(who, "POST", "/pulls", {"source": source, "title": title, "body": body})

    def show(self, number=1, who="rita"):
        return self.ok(who, "GET", f"/pulls/{number}")

    def review(self, who, verdict, commit, number=1, body=""):
        return self.ask(who, "POST", f"/pulls/{number}/reviews",
                        {"commit": commit, "verdict": verdict, "body": body})

    def merge(self, head, number=1, who="bob"):
        return self.ask(who, "POST", f"/pulls/{number}/merge", {"head": head})

    def protect(self, approvals=1, checks=(), up_to_date=False, who="ada"):
        return self.ask(who, "PUT", "/protection", {"protection": {
            "approvals": approvals, "checks": list(checks), "up_to_date": up_to_date}})

    def at(self, who):
        """The first arguments of the functions in `forge.pulls`."""
        from forge import db

        with self.pool.connection() as conn:
            user = db.find_user(conn, who)[0]
        return self.pool, self.server.storage, user, "ada", "shop"


def refused(reply, status, reason=None):
    assert (reply.status, (reply.json or {}).get("reason")) == (status, reason), reply.body
    return True


@pytest.fixture
def team(shop):
    return Team(shop)
