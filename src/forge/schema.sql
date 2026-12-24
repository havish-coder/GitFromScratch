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
