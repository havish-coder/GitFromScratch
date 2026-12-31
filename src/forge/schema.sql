-- The Forge database. Git objects and branches are files; this holds people, roles and
-- the push log. Safe to run again: every table is IF NOT EXISTS.
--
-- Ids are GENERATED ALWAYS AS IDENTITY: the database counts them, a number is never given
-- twice (not even after a delete or a rollback), and a repo's folder is named by its id.

-- UNIQUE makes "is this name taken?" and "take it" one step, even for two sign-ups at once.
-- The CHECK makes it impossible to store a plain password by mistake.
-- PostgreSQL repeats a refused row in its error text, so that error must never be logged.
CREATE TABLE IF NOT EXISTS users (
    id            bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name          text        NOT NULL UNIQUE,
    password_hash text        NOT NULL
        CHECK (password_hash ~ '^scrypt\$[0-9]+\$[0-9]+\$[0-9]+\$[0-9a-f]{32}\$[0-9a-f]{64}$'),
    created       timestamptz NOT NULL DEFAULT now()
);

-- Only the SHA-256 of a login token is stored, so a copy of this table logs nobody in.
-- The CHECK refuses a token stored as it is.
CREATE TABLE IF NOT EXISTS tokens (
    hash    text        PRIMARY KEY CHECK (hash ~ '^[0-9a-f]{64}$'),
    user_id bigint      NOT NULL REFERENCES users,
    expires timestamptz NOT NULL
);

-- A repo name is unique per owner, not overall: ada/shop and bob/shop are two repos.
CREATE TABLE IF NOT EXISTS repos (
    id       bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    owner_id bigint      NOT NULL REFERENCES users,
    name     text        NOT NULL,
    created  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (owner_id, name)
);

-- The primary key gives a user at most one role in a repo. The owner has no row here:
-- repos.owner_id already says who it is.
CREATE TABLE IF NOT EXISTS collaborators (
    repo_id bigint NOT NULL REFERENCES repos,
    user_id bigint NOT NULL REFERENCES users,
    role    text   NOT NULL CHECK (role IN ('read', 'write', 'admin')),
    PRIMARY KEY (repo_id, user_id)
);

-- The push log: who moved which branch from where to where. A null old is a new branch,
-- a null new is a delete. A CHECK lets null pass the hash pattern; the last one refuses
-- a push that changes nothing, which also covers both being null.
CREATE TABLE IF NOT EXISTS pushes (
    id      bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    repo_id bigint      NOT NULL REFERENCES repos,
    user_id bigint      NOT NULL REFERENCES users,
    branch  text        NOT NULL,
    old     text        CHECK (old ~ '^[0-9a-f]{40}$'),
    new     text        CHECK (new ~ '^[0-9a-f]{40}$'),
    forced  boolean     NOT NULL,
    pushed  timestamptz NOT NULL DEFAULT now(),
    CHECK (old IS DISTINCT FROM new)
);

-- Pull requests. The files decide: if a branch and a row disagree about a merge, the
-- branch is right and the row is corrected. A number is the highest of the repo's pull
-- requests and issues plus one; rows are never deleted, so none is used twice.
CREATE TABLE IF NOT EXISTS pulls (
    id        bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    repo_id   bigint      NOT NULL REFERENCES repos,
    number    integer     NOT NULL CHECK (number > 0),
    author_id bigint      NOT NULL REFERENCES users,
    source    text        NOT NULL,
    title     text        NOT NULL,
    body      text        NOT NULL,
    state     text        NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'merged', 'closed')),
    opened    timestamptz NOT NULL DEFAULT now(),
    ended     timestamptz,
    ended_by  bigint      REFERENCES users,
    -- The planned merge, saved before main moves; for a merged one, the merge that was made.
    -- For a closed one, base and head are where the branches were (null: source was gone).
    base      text        CHECK (base ~ '^[0-9a-f]{40}$'),
    head      text        CHECK (head ~ '^[0-9a-f]{40}$'),
    made      text        CHECK (made ~ '^[0-9a-f]{40}$'),
    UNIQUE (repo_id, number),
    CHECK ((state = 'open') = (ended IS NULL)),
    CHECK (made IS NULL OR (base IS NOT NULL AND head IS NOT NULL AND ended_by IS NOT NULL)),
    CHECK (state <> 'merged' OR made IS NOT NULL),
    CHECK (state <> 'closed' OR made IS NULL)
);
-- One open pull request for each source branch.
CREATE UNIQUE INDEX IF NOT EXISTS pulls_open ON pulls (repo_id, source) WHERE state = 'open';

CREATE TABLE IF NOT EXISTS reviews (
    id      bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    pull_id bigint      NOT NULL REFERENCES pulls,
    user_id bigint      NOT NULL REFERENCES users,
    commit  text        NOT NULL CHECK (commit ~ '^[0-9a-f]{40}$'),
    verdict text        NOT NULL CHECK (verdict IN ('approve', 'request changes', 'withdraw')),
    body    text        NOT NULL,
    created timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS reviews_pull ON reviews (pull_id);

-- A comment on the whole pull request has no path, side and line; one on a line has all three.
CREATE TABLE IF NOT EXISTS comments (
    id      bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    pull_id bigint      NOT NULL REFERENCES pulls,
    user_id bigint      NOT NULL REFERENCES users,
    commit  text        NOT NULL CHECK (commit ~ '^[0-9a-f]{40}$'),
    path    text,
    side    text        CHECK (side IN ('old', 'new')),
    line    integer     CHECK (line > 0),
    body    text        NOT NULL,
    created timestamptz NOT NULL DEFAULT now(),
    CHECK (num_nulls(path, side, line) IN (0, 3))
);
CREATE INDEX IF NOT EXISTS comments_pull ON comments (pull_id);

-- Results of checks on a commit. The newest row of each name counts.
CREATE TABLE IF NOT EXISTS checks (
    id      bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    repo_id bigint      NOT NULL REFERENCES repos,
    commit  text        NOT NULL CHECK (commit ~ '^[0-9a-f]{40}$'),
    name    text        NOT NULL,
    state   text        NOT NULL CHECK (state IN ('pending', 'success', 'failure')),
    user_id bigint      NOT NULL REFERENCES users,
    created timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS checks_commit ON checks (repo_id, commit);

-- No row: main isn't protected.
CREATE TABLE IF NOT EXISTS protections (
    repo_id    bigint  PRIMARY KEY REFERENCES repos,
    approvals  integer NOT NULL CHECK (approvals BETWEEN 0 AND 10),
    checks     text[]  NOT NULL,
    up_to_date boolean NOT NULL
);

-- What the engine still has to look at. A row is deleted together with creating its runs.
CREATE TABLE IF NOT EXISTS events (
    id      bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    repo_id bigint      NOT NULL REFERENCES repos,
    user_id bigint      NOT NULL REFERENCES users,
    kind    text        NOT NULL CHECK (kind IN ('push', 'pull request')),
    branch  text        NOT NULL,
    commit  text        NOT NULL CHECK (commit ~ '^[0-9a-f]{40}$'),
    created timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS runs (
    id       bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    repo_id  bigint      NOT NULL REFERENCES repos,
    number   integer     NOT NULL CHECK (number > 0),
    workflow text        NOT NULL,           -- the file name, like ci.yml
    title    text        NOT NULL,           -- its `name:`, or the file name
    trigger  text        NOT NULL CHECK (trigger IN ('push', 'pull request', 'schedule', 'manual')),
    again_of bigint      REFERENCES runs,    -- made by "Run again" from this one
    branch   text        NOT NULL,
    commit   text        NOT NULL CHECK (commit ~ '^[0-9a-f]{40}$'),
    user_id  bigint      NOT NULL REFERENCES users,
    reports  boolean     NOT NULL,
    error    text,                           -- why the file can't be used; then it has no jobs
    created  timestamptz NOT NULL DEFAULT now(),
    ended    timestamptz,
    UNIQUE (repo_id, number),
    CHECK (error IS NULL OR ended IS NOT NULL),
    CHECK (reports = (trigger IN ('push', 'pull request')))
);
-- One run for each workflow and commit, however often the engine looks.
CREATE UNIQUE INDEX IF NOT EXISTS runs_once ON runs (repo_id, workflow, commit)
    WHERE reports AND again_of IS NULL;
-- At most one of them is going, so an older one can never overwrite a newer check.
CREATE UNIQUE INDEX IF NOT EXISTS runs_going ON runs (repo_id, workflow, commit)
    WHERE reports AND ended IS NULL;
CREATE INDEX IF NOT EXISTS runs_open ON runs (repo_id, id) WHERE ended IS NULL;

CREATE TABLE IF NOT EXISTS runners (
    id         bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name       text        NOT NULL UNIQUE,
    token_hash text        NOT NULL UNIQUE,
    created    timestamptz NOT NULL DEFAULT now(),
    seen       timestamptz
);

CREATE TABLE IF NOT EXISTS jobs (
    id        bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id    bigint      NOT NULL REFERENCES runs,
    name      text        NOT NULL,
    needs     text[]      NOT NULL,
    image     text        NOT NULL,
    steps     text[]      NOT NULL,
    state     text        NOT NULL CHECK (state IN
              ('waiting', 'queued', 'running', 'success', 'failure', 'skipped', 'cancelled')),
    reason    text,                          -- why it failed, in words
    tries     integer     NOT NULL DEFAULT 0,
    runner_id bigint      REFERENCES runners,
    key_hash  text,                          -- of the newest hand-out
    alive     timestamptz,                   -- when its runner was last heard
    used      interval    NOT NULL DEFAULT '0',  -- running time of this try, without gaps
    log_size  bigint      NOT NULL DEFAULT 0,    -- of this try
    started   timestamptz,
    ended     timestamptz,
    UNIQUE (run_id, name),
    CHECK (state <> 'running' OR (key_hash IS NOT NULL AND alive IS NOT NULL)),
    CHECK ((ended IS NOT NULL) = (state IN ('success', 'failure', 'skipped', 'cancelled')))
);
CREATE INDEX IF NOT EXISTS jobs_queued ON jobs (id) WHERE state = 'queued';
CREATE INDEX IF NOT EXISTS jobs_running ON jobs (alive) WHERE state = 'running';

CREATE TABLE IF NOT EXISTS log_parts (
    job_id bigint  NOT NULL REFERENCES jobs,
    try    integer NOT NULL,
    start  bigint  NOT NULL,                 -- position of its first byte in the log of this try
    data   bytea   NOT NULL,
    PRIMARY KEY (job_id, try, start)
);

CREATE TABLE IF NOT EXISTS schedules (
    repo_id  bigint      NOT NULL REFERENCES repos,
    workflow text        NOT NULL,
    cron     text        NOT NULL,
    next     timestamptz NOT NULL,
    PRIMARY KEY (repo_id, workflow, cron)
);

-- Deployment (contract m8.md, section 2).
CREATE TABLE IF NOT EXISTS deployers (
    id         bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name       text        NOT NULL UNIQUE,
    token_hash text        NOT NULL UNIQUE,
    created    timestamptz NOT NULL DEFAULT now(),
    seen       timestamptz
);

-- A repo has a row once deployment was turned on. The row stays, so its ports stay too.
CREATE TABLE IF NOT EXISTS targets (
    repo_id   bigint  PRIMARY KEY REFERENCES repos,
    slot      integer NOT NULL UNIQUE CHECK (slot BETWEEN 0 AND 9),  -- ports 8001 + 10 * slot and up, on 127.0.0.2
    is_on     boolean NOT NULL,
    automatic boolean NOT NULL DEFAULT false                         -- prod without an approval
);

CREATE TABLE IF NOT EXISTS releases (
    id       bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    repo_id  bigint      NOT NULL REFERENCES repos,
    number   integer     NOT NULL CHECK (number > 0),
    commit   text        NOT NULL CHECK (commit ~ '^[0-9a-f]{40}$'),
    config   jsonb,                          -- what deploy.yml said
    error    text,                           -- why it can't be used; then there are no deployments
    image_id text        CHECK (image_id ~ '^sha256:[0-9a-f]{64}$'),   -- set once, by the build
    created  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (repo_id, number),
    UNIQUE (repo_id, commit),
    UNIQUE (repo_id, id),                    -- for the reference below
    CHECK ((config IS NULL) = (error IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS deployments (
    id          bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    repo_id     bigint      NOT NULL REFERENCES repos,
    release_id  bigint      NOT NULL,
    stage       text        NOT NULL CHECK (stage IN ('build', 'dev', 'qa', 'uat', 'prod')),
    kind        text        NOT NULL CHECK (kind IN ('next', 'again', 'rollback')),
    state       text        NOT NULL CHECK (state IN
                ('waiting', 'queued', 'running', 'success', 'failure', 'cancelled')),
    user_id     bigint      REFERENCES users,  -- who approved it or asked for it, else null
    reason      text,                          -- why it failed or was cancelled, in words
    log         bytea       NOT NULL DEFAULT '',   -- a program's output may hold any byte
    tries       integer     NOT NULL DEFAULT 0,
    deployer_id bigint      REFERENCES deployers,
    key_hash    text,
    alive       timestamptz,
    used        interval    NOT NULL DEFAULT '0',  -- running time of this try, without gaps
    created     timestamptz NOT NULL DEFAULT now(),
    started     timestamptz,
    ended       timestamptz,
    FOREIGN KEY (repo_id, release_id) REFERENCES releases (repo_id, id),  -- never another repo's
    CHECK (state <> 'waiting' OR stage = 'prod'),
    CHECK (state <> 'running' OR (key_hash IS NOT NULL AND alive IS NOT NULL)),
    CHECK ((ended IS NOT NULL) = (state IN ('success', 'failure', 'cancelled')))
);
CREATE UNIQUE INDEX IF NOT EXISTS deployments_running ON deployments (repo_id, stage)
    WHERE state = 'running';
CREATE UNIQUE INDEX IF NOT EXISTS deployments_queued ON deployments (repo_id, stage)
    WHERE state = 'queued';
-- Apart from the queued ones: a release that waits for an approval must not block a rollback.
CREATE UNIQUE INDEX IF NOT EXISTS deployments_waiting ON deployments (repo_id, stage)
    WHERE state = 'waiting';

-- Issues. They share their numbers with pull requests, so #12 means one thing in a repo.
CREATE TABLE IF NOT EXISTS issues (
    id        bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    repo_id   bigint      NOT NULL REFERENCES repos,
    number    integer     NOT NULL CHECK (number > 0),  -- shared with pulls
    author_id bigint      NOT NULL REFERENCES users,
    title     text        NOT NULL,
    body      text        NOT NULL,
    state     text        NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'closed')),
    opened    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (repo_id, number)
);

-- What was said and done, in order. Rows are only added.
CREATE TABLE IF NOT EXISTS issue_notes (
    id       bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    issue_id bigint      NOT NULL REFERENCES issues,
    user_id  bigint      NOT NULL REFERENCES users,
    kind     text        NOT NULL CHECK (kind IN ('comment', 'close', 'reopen')),
    body     text        NOT NULL DEFAULT '',
    pull_id  bigint      REFERENCES pulls,  -- the merge that closed it, else null
    created  timestamptz NOT NULL DEFAULT now(),
    CHECK (pull_id IS NULL OR kind = 'close'),
    CHECK (kind = 'comment' OR body = '')
);
CREATE INDEX IF NOT EXISTS issue_notes_issue ON issue_notes (issue_id);

-- Which issues a pull request closes when it is merged.
CREATE TABLE IF NOT EXISTS fixes (
    pull_id  bigint NOT NULL REFERENCES pulls,
    issue_id bigint NOT NULL REFERENCES issues,
    PRIMARY KEY (pull_id, issue_id)
);
CREATE INDEX IF NOT EXISTS fixes_issue ON fixes (issue_id);
