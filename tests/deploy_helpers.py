"""What the tests of deployment share (docs/contracts/m8.md).

`Shop` is one repo with deployment turned on. Every call is a transaction of its own, as in
the server, so the database's now() moves on between them.
"""

from run_helpers import change, rows, tx

CONFIG = {"image": "tinyforge/job", "start": "run", "port": 8000, "smoke": "/", "settings": {}}
STAGES = ("build", "dev", "qa", "uat", "prod")


def rules():
    from forge import deploys_db

    return deploys_db


def commit_of(number):
    return f"{number:040x}"


def image_of(number):
    return f"sha256:{number:064x}"


def clean_deployers(pool):
    with pool.connection() as conn:
        conn.execute("SET LOCAL lock_timeout = '10s'")
        conn.execute("TRUNCATE deployers CASCADE")
        return conn.execute(
            "INSERT INTO deployers (name, token_hash) VALUES ('pc', 'x') RETURNING id"
        ).fetchone()[0]


class Shop:
    def __init__(self, pool, password_hash, automatic=False):
        from forge import db

        self.pool, self.deployer = pool, clean_deployers(pool)
        self.user = tx(pool, db.add_user, "ada", password_hash).id
        self.repo = self.add_repo("shop", automatic)

    def add_repo(self, name, automatic=False):
        from forge import db

        repo = tx(self.pool, db.add_repo, self.user, name).id
        self.do("turn", repo, True, automatic)
        return repo

    def do(self, name, *args, **kwargs):
        return tx(self.pool, getattr(rules(), name), *args, **kwargs)

    def release(self, number, repo=None):
        """Release `number`, whose build is now queued."""
        return self.do("add_release", repo or self.repo, commit_of(number), CONFIG)

    def take(self):
        return self.do("take", self.deployer)

    def finish(self, taken, state="success", reason=None, image=None):
        if taken.stage == "build" and state == "success" and image is None:
            image = image_of(int(taken.commit, 16))
        self.do("finish", taken.id, taken.key, state, reason, image)

    def run(self, state="success"):
        """Take the next one and finish it; "3 qa": which one it was."""
        taken = self.take()
        assert taken is not None, self.now()
        self.finish(taken, state)
        return f"{int(taken.commit, 16)} {taken.stage}"

    def run_all(self):
        """Everything that is queued, one after another."""
        done = []
        while (taken := self.take()) is not None:
            self.finish(taken)
            done.append(f"{int(taken.commit, 16)} {taken.stage}")
        return done

    def deploy(self, *numbers):
        """Each release through to prod, approved."""
        for number in numbers:
            self.release(number)
            self.run_all()
            if waiting := self.find("prod", "waiting"):
                self.do("approve", self.repo, waiting["id"], self.user)
                self.run_all()

    def all(self, repo=None):
        return rows(self.pool, "SELECT deployments.*, releases.number, releases.commit"
                    " FROM deployments JOIN releases ON releases.id = release_id"
                    " WHERE deployments.repo_id = %s ORDER BY deployments.id", repo or self.repo)

    def find(self, stage, state=None, number=None):
        """The newest that fits, or None."""
        found = [d for d in self.all() if d["stage"] == stage and state in (None, d["state"])
                 and number in (None, d["number"])]
        return found[-1] if found else None

    def now(self):
        """["1 build success", ...], for reading at a glance."""
        return [f"{d['number']} {d['stage']} {d['state']}" for d in self.all()]

    def live(self, stage):
        found = self.do("live", self.repo, stage)
        return found and found.number

    def age(self, taken, seconds, column="alive"):
        change(self.pool, f"UPDATE deployments SET {column} = {column}"
               " - make_interval(secs => %s) WHERE id = %s", seconds, taken.id)
