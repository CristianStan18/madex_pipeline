"""SQLite schema and connections.

One row per decision, trade and heartbeat, keyed so that ingesting the same
file twice changes nothing. `source` is 'live' or 'tester'. All times are
broker server time, stored as 'YYYY-MM-DD HH:MM:SS' text, which sorts
correctly and works with SQLite's date functions.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    id          INTEGER PRIMARY KEY,
    source      TEXT    NOT NULL,
    symbol      TEXT    NOT NULL,
    time        TEXT    NOT NULL,
    dir         INTEGER NOT NULL,
    taken       INTEGER NOT NULL,
    reason      TEXT    NOT NULL,          -- 'taken' or the reason it was skipped
    slope_atr   REAL, body_atr REAL, atr_pts REAL,
    spread_pts  REAL, spread_atr REAL,
    bid         REAL, ask REAL, req_price REAL, fill_price REAL, slip_pts REAL,
    sl_pts      REAL, tp_pts REAL, lots REAL,
    retcode     INTEGER, order_id INTEGER
);
CREATE INDEX IF NOT EXISTS ix_decisions_order ON decisions (source, symbol, order_id);
-- A row is a duplicate only if everything that identifies it matches: an EA
-- restarted inside one minute can log two different decisions with the same
-- second and direction (one skipped, one taken), and both must be kept.
CREATE UNIQUE INDEX IF NOT EXISTS ux_decisions_row
    ON decisions (source, symbol, time, dir, taken, reason, IFNULL(order_id, 0));

CREATE TABLE IF NOT EXISTS trades (
    id          INTEGER PRIMARY KEY,
    source      TEXT    NOT NULL,
    symbol      TEXT    NOT NULL,
    position_id INTEGER NOT NULL,
    dir         INTEGER NOT NULL,
    entry_time  TEXT    NOT NULL,
    entry_price REAL,
    exit_time   TEXT    NOT NULL,
    exit_price  REAL,
    exit_kind   TEXT,                      -- 'sl' | 'tp' | 'time' | 'other'
    pnl_pts     REAL    NOT NULL,
    profit      REAL, commission REAL, swap REAL,
    held_secs   INTEGER, lots REAL,
    UNIQUE (source, symbol, position_id, entry_time)
);
CREATE INDEX IF NOT EXISTS ix_trades_entry ON trades (source, symbol, entry_time);

CREATE TABLE IF NOT EXISTS heartbeat (
    source      TEXT    NOT NULL,
    symbol      TEXT    NOT NULL,
    time        TEXT    NOT NULL,
    connected   INTEGER, algo_on INTEGER, in_session INTEGER, in_position INTEGER,
    spread_pts  REAL,
    PRIMARY KEY (source, symbol, time)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS ingest_state (
    path        TEXT PRIMARY KEY,
    size        INTEGER NOT NULL,
    mtime       REAL    NOT NULL,
    rows_read   INTEGER NOT NULL,
    rows_added  INTEGER NOT NULL,
    rows_bad    INTEGER NOT NULL,
    ingested_at TEXT    NOT NULL
);

-- One row per run of the review agent. Everything needed to reproduce or
-- audit a run is kept: the facts it was given, the exact prompt, the raw
-- reply, and which model produced it.
CREATE TABLE IF NOT EXISTS reviews (
    id                INTEGER PRIMARY KEY,
    symbol            TEXT    NOT NULL,
    day               TEXT    NOT NULL,
    created_at        TEXT    NOT NULL,
    status            TEXT    NOT NULL,      -- 'ok' | 'failed'
    model             TEXT, base_url TEXT,
    facts_json        TEXT    NOT NULL,
    flags_json        TEXT    NOT NULL,
    prompt            TEXT,
    raw_response      TEXT,
    review_json       TEXT,
    ungrounded_json   TEXT,                  -- numbers in the text not found in the facts
    error             TEXT,
    duration_ms       INTEGER, prompt_tokens INTEGER, completion_tokens INTEGER
);
CREATE INDEX IF NOT EXISTS ix_reviews_day ON reviews (symbol, day, id);

CREATE TABLE IF NOT EXISTS hypotheses (
    id            INTEGER PRIMARY KEY,
    review_id     INTEGER NOT NULL REFERENCES reviews (id),
    symbol        TEXT    NOT NULL,
    day           TEXT    NOT NULL,
    title         TEXT    NOT NULL,
    statement     TEXT    NOT NULL,
    rationale     TEXT,
    evidence_json TEXT,
    spec_json     TEXT    NOT NULL,          -- the testable form: conditions + expectation
    refuted_if    TEXT,
    history_json  TEXT,                      -- the same conditions checked on the tester run
    status        TEXT    NOT NULL DEFAULT 'proposed',   -- 'proposed' | 'approved' | 'rejected'
    decided_at    TEXT,
    note          TEXT
);
CREATE INDEX IF NOT EXISTS ix_hypotheses_status ON hypotheses (symbol, status, id);

-- Every experiment ever run is kept, including failures, so the number of
-- tests behind any result is always known.
CREATE TABLE IF NOT EXISTS experiments (
    id            INTEGER PRIMARY KEY,
    created_at    TEXT    NOT NULL,
    symbol        TEXT    NOT NULL,
    name          TEXT    NOT NULL,
    spec_json     TEXT    NOT NULL,
    spec_hash     TEXT    NOT NULL,
    hypothesis_id INTEGER REFERENCES hypotheses (id),
    dataset_json  TEXT,
    n_on_dataset  INTEGER,                   -- this is test number n on this data
    dev_json      TEXT,                      -- results on the development part
    verdict       TEXT,
    holdout_json  TEXT,                      -- results on the held-back part, run at most once
    holdout_at    TEXT,
    error         TEXT
);
CREATE INDEX IF NOT EXISTS ix_experiments_hash ON experiments (symbol, spec_hash);

-- Ideas typed in words for the Research section, and their translation into
-- the rule language. Nothing is tested until a person confirms the rule.
CREATE TABLE IF NOT EXISTS ideas (
    id            INTEGER PRIMARY KEY,
    symbol        TEXT    NOT NULL,
    created_at    TEXT    NOT NULL,
    text          TEXT    NOT NULL,          -- the idea in the person's words
    status        TEXT    NOT NULL,          -- draft | not_expressible | failed | confirmed | rejected
    long_rule     TEXT, short_rule TEXT,     -- the current rule, as translated or as edited
    exit_json     TEXT,
    assumptions_json TEXT,                   -- readings the translator had to choose
    missing_json  TEXT,                      -- what the language lacks, when not expressible
    model         TEXT, prompt TEXT, raw_response TEXT, error TEXT,
    edited        INTEGER NOT NULL DEFAULT 0,
    decided_at    TEXT
);

-- One row per call of the research agent (agent B).
CREATE TABLE IF NOT EXISTS research_runs (
    id              INTEGER PRIMARY KEY,
    hypothesis_id   INTEGER NOT NULL REFERENCES hypotheses (id),
    symbol          TEXT    NOT NULL,
    created_at      TEXT    NOT NULL,
    status          TEXT    NOT NULL,        -- 'ok' | 'failed'
    model           TEXT, base_url TEXT,
    prompt          TEXT,
    raw_response    TEXT,
    proposals_json  TEXT,                    -- what the agent proposed, and what happened to each
    error           TEXT,
    duration_ms     INTEGER, prompt_tokens INTEGER, completion_tokens INTEGER
);

CREATE TABLE IF NOT EXISTS idea_runs (       -- agent B on a research idea
    id              INTEGER PRIMARY KEY,
    idea_id         INTEGER NOT NULL REFERENCES ideas (id),
    symbol          TEXT    NOT NULL,
    created_at      TEXT    NOT NULL,
    status          TEXT    NOT NULL,        -- 'ok' | 'failed'
    model           TEXT, base_url TEXT,
    prompt          TEXT,
    raw_response    TEXT,
    proposals_json  TEXT,
    error           TEXT,
    duration_ms     INTEGER, prompt_tokens INTEGER, completion_tokens INTEGER
);
"""


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    # One connection per request, but FastAPI may open and close it on
    # different worker threads, so SQLite's same-thread check must be off.
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")     # readers do not block the ingester
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


# Columns added after the first release. Existing databases get them on start.
MIGRATIONS = [
    ("experiments", "proposer", "TEXT NOT NULL DEFAULT 'user'"),   # 'user' | 'agent_b'
    ("experiments", "rationale", "TEXT"),
    ("experiments", "research_id", "INTEGER"),
    ("experiments", "kind", "TEXT NOT NULL DEFAULT 'filter'"),  # 'filter' (optimisation) | 'signal' (research)
    ("experiments", "idea_id", "INTEGER"),
    ("experiments", "idea_run_id", "INTEGER"),                 # agent B run on an idea
    ("reviews", "repeats_json", "TEXT"),                       # hypotheses dropped as repeats
]


def _upgrade_decisions(conn: sqlite3.Connection) -> None:
    """Databases made before December keyed decisions on (time, dir) alone,
    which silently dropped the second of two decisions logged in the same
    second. Rebuild the table without that rule, and forget which decision
    files were read so the next ingest restores any row that was dropped."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='decisions'").fetchone()
    if row is None or "UNIQUE (source, symbol, time, dir)" not in row[0]:
        return
    cols = [r[1] for r in conn.execute("PRAGMA table_info(decisions)")]
    keep = ", ".join(c for c in cols if c != "id")
    conn.executescript(f"""
        ALTER TABLE decisions RENAME TO decisions_old;
        DROP INDEX IF EXISTS ix_decisions_order;
        {SCHEMA.split("CREATE TABLE IF NOT EXISTS trades")[0]}
        INSERT INTO decisions ({keep}) SELECT {keep} FROM decisions_old;
        DROP TABLE decisions_old;
        DELETE FROM ingest_state WHERE path LIKE '%_decisions.csv';
    """)


def init(path: Path) -> None:
    conn = connect(path)
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='decisions'").fetchone():
            _upgrade_decisions(conn)
        conn.executescript(SCHEMA)
        for table, col, decl in MIGRATIONS:
            have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        conn.commit()
    finally:
        conn.close()
