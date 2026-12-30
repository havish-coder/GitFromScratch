"""The workflow engine: it turns events into runs, green commits of main into releases, and
notices dead runners and deployers.

The invariant: a round may be repeated after a crash at any point. Runs are asked for more
often than needed (by events, and again by looking at the branches), the database keeps one
of each, and an event is deleted in the transaction that creates its runs.
"""

import logging
import threading
from datetime import timedelta

import psycopg

from forge import cron, deploys, deploys_db, jobs_db, workflow
from forge.workflow import BadWorkflow
from tgit import refs
from tgit.repo import TgitError

log = logging.getLogger("forge")
GAP = timedelta(seconds=30)
LOOK_EVERY = timedelta(seconds=60)
UNREADABLE = (TgitError, OSError, ValueError)  # ValueError: text that isn't UTF-8


def _report(what, error):
    """Log without the text of a database error: it may repeat a whole row."""
    if isinstance(error, psycopg.Error):
        log.error("engine, %s: database error %s", what, type(error).__name__)
    else:
        log.error("engine, %s: %s: %s", what, type(error).__name__, error)


class Engine:
    def __init__(self, pool, storage):
        self.pool, self.storage = pool, storage
        self.last_round = self.last_look = None  # database times
        self._looked = {}  # (repo id, branch): the commit
        self._unreadable = {}  # repo id: the commit whose deploy.yml is already in the log
        self._stop = threading.Event()

    def run(self, stop):
        """A round every second until `stop` is set."""
        self._stop = stop
        while not stop.is_set():
            self.round()
            stop.wait(1)

    def round(self):
        """Each part runs also if the one before it failed."""
        for part in (self._gap, self._events, self._look, self._schedules, self._dead,
                     self._releases):
            if self._stop.is_set():
                return
            try:
                part()
            except Exception as error:
                _report(part.__name__.strip("_"), error)

    def _now(self, conn):
        return conn.execute("SELECT now()").fetchone()[0]

    def _gap(self):
        """After a start or a pause, no runner is blamed for silence we didn't hear."""
        with self.pool.connection() as conn:
            now = self._now(conn)
            if self.last_round is None or now - self.last_round > GAP:
                jobs_db.forgive(conn)
                deploys_db.forgive(conn)
        self.last_round = now  # only once that is committed

    def _dead(self):
        with self.pool.connection() as conn:
            # If `_gap` just failed after a pause, forgiving has to come first.
            if self.last_round is not None and self._now(conn) - self.last_round <= GAP:
                jobs_db.dead_jobs(conn)
                deploys_db.silent(conn)

    # --- releases ------------------------------------------------------------------

    def _releases(self):
        """The newest commit of main becomes a release once its workflows have succeeded."""
        with self.pool.connection() as conn:
            repos = conn.execute(
                "SELECT repo_id FROM targets WHERE is_on ORDER BY repo_id").fetchall()
        for (repo_id,) in repos:
            if self._stop.is_set():
                return
            commit = None
            try:
                folder = self.storage.folder(repo_id)
                commit = deploys.newest(folder)
                with self.pool.connection() as conn:
                    if not deploys.is_release(conn, repo_id, commit):
                        made, why = deploys.candidate(conn, folder, repo_id, commit)
                        if why is None:
                            deploys_db.add_release(conn, repo_id, commit, made)
            except psycopg.OperationalError:
                raise
            except Exception as error:
                if self._unreadable.get(repo_id, "") != commit:  # not again every second
                    self._unreadable[repo_id] = commit
                    _report(f"release of repo {repo_id}", error)

    # --- runs --------------------------------------------------------------------

    def _read(self, folder, commit):
        """{file name: its Workflow or BadWorkflow} of a commit."""
        found = workflow.files(folder, commit)
        for name, data in found.items():
            if isinstance(data, bytes):
                try:
                    found[name] = workflow.read(data, name)
                except BadWorkflow as bad:
                    found[name] = bad
        return found

    def _create(self, conn, repo_id, found, triggers, branch, commit, user_id):
        """One run for each file that matches a trigger. What a bad file's triggers are
        nobody knows, so it matches the first."""
        for name, made in found.items():
            for trigger in triggers:
                if isinstance(made, BadWorkflow) or workflow.matches(made, trigger, branch):
                    jobs_db.add_run(
                        conn, repo_id, name, made, trigger, branch, commit, user_id)
                    break

    def _sync_schedules(self, conn, repo_id, found):
        """Make the schedules of the repo those of `found`, the files of main. The `next`
        of a line that stays is kept."""
        wanted = {
            (name, line)
            for name, made in found.items() if not isinstance(made, BadWorkflow)
            for line in made.crons
        }
        conn.execute(
            "DELETE FROM schedules WHERE repo_id = %s AND (workflow, cron) NOT IN"
            " (SELECT * FROM unnest(%s::text[], %s::text[]))",
            (repo_id, [name for name, _ in wanted], [line for _, line in wanted]),
        )
        now = self._now(conn)
        for name, line in sorted(wanted):
            conn.execute(
                "INSERT INTO schedules (repo_id, workflow, cron, next) VALUES (%s, %s, %s, %s)"
                " ON CONFLICT DO NOTHING",
                (repo_id, name, line, cron.after(line, now)),
            )

    # --- events ------------------------------------------------------------------

    def _events(self):
        with self.pool.connection() as conn:
            events = conn.execute(
                "SELECT id, repo_id, user_id, kind, branch, commit FROM events ORDER BY id"
            ).fetchall()
        for event in events:
            if self._stop.is_set():
                return
            try:
                self._event(*event)
            except psycopg.OperationalError:
                raise  # the database is away or busy: the rest waits for the next round
            except Exception as error:
                _report(f"event {event[0]}", error)

    def _event(self, event_id, repo_id, user_id, kind, branch, commit):
        folder = self.storage.folder(repo_id)
        found, is_tip = {}, False
        try:  # before the transaction: no lock is held while files are read
            found = self._read(folder, commit)
            main = refs.read_head(folder)[0]
            is_tip = branch == main and refs.branches(folder).get(main) == commit
        except UNREADABLE as error:
            _report(f"event {event_id} is dropped, repo {repo_id}", error)
        with self.pool.connection() as conn:
            triggers = ("pull request",)
            if kind == "push":
                opened = conn.execute(
                    "SELECT 1 FROM pulls WHERE repo_id = %s AND source = %s AND state = 'open'",
                    (repo_id, branch),
                ).fetchone()
                triggers = ("push", "pull request") if opened else ("push",)
            self._create(conn, repo_id, found, triggers, branch, commit, user_id)
            if is_tip:
                self._sync_schedules(conn, repo_id, found)
            conn.execute("DELETE FROM events WHERE id = %s", (event_id,))

    # --- the look ----------------------------------------------------------------

    def _look(self):
        """Ask for the runs that a lost event would have made: of the newest commit of
        every branch of every repo. Each is read once."""
        with self.pool.connection() as conn:
            now = self._now(conn)
            if self.last_look is not None and now - self.last_look < LOOK_EVERY:
                return
            repos = conn.execute("SELECT id, owner_id FROM repos ORDER BY id").fetchall()
            authors = {
                (repo_id, source): author for repo_id, source, author in conn.execute(
                    "SELECT repo_id, source, author_id FROM pulls WHERE state = 'open'")
            }
        for repo_id, owner_id in repos:
            try:
                folder = self.storage.folder(repo_id)
                main = refs.read_head(folder)[0]
                tips = refs.branches(folder)
            except Exception as error:
                _report(f"looking at repo {repo_id}", error)
                continue
            for branch, commit in tips.items():
                if self._stop.is_set():
                    return
                if self._looked.get((repo_id, branch)) == commit:
                    continue
                try:
                    self._look_at(
                        repo_id, folder, branch, commit, authors.get((repo_id, branch)),
                        owner_id, branch == main)
                except psycopg.OperationalError:
                    raise
                except Exception as error:
                    _report(f"looking at {branch} of repo {repo_id}", error)
        self.last_look = now

    def _look_at(self, repo_id, folder, branch, commit, author_id, owner_id, is_main):
        """`author_id` is that of the open pull request from `branch`, or None."""
        found = self._read(folder, commit)
        triggers = ("push",) if author_id is None else ("push", "pull request")
        with self.pool.connection() as conn:
            pusher = conn.execute(
                "SELECT user_id FROM pushes WHERE repo_id = %s AND branch = %s AND new = %s"
                " ORDER BY id DESC LIMIT 1",
                (repo_id, branch, commit),
            ).fetchone()
            user_id = pusher[0] if pusher else author_id or owner_id
            self._create(conn, repo_id, found, triggers, branch, commit, user_id)
            if is_main:
                self._sync_schedules(conn, repo_id, found)
        self._looked[repo_id, branch] = commit  # only now: a failed one is tried again

    # --- schedules ---------------------------------------------------------------

    def _schedules(self):
        with self.pool.connection() as conn:
            due = conn.execute(
                "SELECT repo_id, workflow, cron FROM schedules WHERE next <= now()"
                " ORDER BY repo_id, workflow, cron"
            ).fetchall()
        for schedule in due:
            if self._stop.is_set():
                return
            try:
                self._scheduled(*schedule)
            except psycopg.OperationalError:
                raise
            except Exception as error:
                _report(f"schedule of repo {schedule[0]}", error)

    def _scheduled(self, repo_id, name, line):
        """One run for all the times that were missed, unless the last isn't finished."""
        folder = self.storage.folder(repo_id)
        commit, made = None, None
        try:
            main = refs.read_head(folder)[0]
            commit = refs.branches(folder).get(main)
            made = self._read(folder, commit).get(name) if commit else None
        except UNREADABLE as error:
            _report(f"schedule of repo {repo_id}", error)
        with self.pool.connection() as conn:
            conn.execute(
                "UPDATE schedules SET next = %s WHERE repo_id = %s AND workflow = %s"
                " AND cron = %s",
                (cron.after(line, self._now(conn)), repo_id, name, line),
            )
            if made is None or isinstance(made, BadWorkflow) or line not in made.crons:
                return
            owner_id, going = conn.execute(
                "SELECT owner_id, EXISTS (SELECT 1 FROM runs WHERE repo_id = repos.id"
                "   AND workflow = %s AND trigger = 'schedule' AND ended IS NULL)"
                " FROM repos WHERE id = %s",
                (name, repo_id),
            ).fetchone()
            if not going:
                jobs_db.add_run(conn, repo_id, name, made, "schedule", main, commit, owner_id)
