"""SQLite schema for runs, managed sessions, delivery attempts and events."""

DDL = """
CREATE TABLE IF NOT EXISTS sessions (
    session_key TEXT PRIMARY KEY,
    backend TEXT,
    account TEXT,
    cwd TEXT,
    owner_session_id TEXT,
    native_session_id TEXT,
    credential_fingerprint TEXT,
    last_run_id TEXT,
    round INTEGER,
    status TEXT NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    run_root TEXT NOT NULL,
    task_id TEXT,
    parent_run_id TEXT,
    session_key TEXT REFERENCES sessions(session_key),
    managed_previous_run_id TEXT,
    round INTEGER,
    owner_session_id TEXT,
    session_scope TEXT,
    cwd TEXT,
    backend TEXT,
    pinned_backend TEXT,
    pinned_account TEXT,
    account TEXT,
    model TEXT,
    effort TEXT,
    access TEXT,
    goal TEXT,
    order_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','running','completed','failed','cancelled','not_sent','unknown')),
    accepted INTEGER NOT NULL DEFAULT 0 CHECK(accepted IN (0,1)),
    dispatch_state TEXT,
    error_code TEXT,
    error TEXT,
    reply TEXT,
    native_session_id TEXT,
    receipt_json TEXT,
    acceptance_json TEXT,
    facts_json TEXT,
    result_meta_json TEXT,
    progress_json TEXT,
    runner_pid INTEGER,
    runner_create_time INTEGER,
    heartbeat_at REAL,
    cancel_state TEXT NOT NULL DEFAULT '' CHECK(cancel_state IN ('','requested','confirmed')),
    cancel_requested_at REAL,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS runs_by_state ON runs(state, finished_at);
CREATE INDEX IF NOT EXISTS runs_by_parent ON runs(parent_run_id);
CREATE INDEX IF NOT EXISTS runs_by_owner ON runs(owner_session_id);
CREATE INDEX IF NOT EXISTS runs_by_session ON runs(session_key);
CREATE INDEX IF NOT EXISTS runs_by_cwd ON runs(cwd);
CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    delivery TEXT NOT NULL CHECK(delivery IN ('not_sent','maybe_sent','confirmed','settled')),
    backend TEXT,
    account TEXT,
    model TEXT,
    native_session_id TEXT,
    turn_id TEXT,
    prepared_at REAL NOT NULL,
    sent_at REAL,
    settled_at REAL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(run_id, seq)
);
CREATE TABLE IF NOT EXISTS run_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT REFERENCES runs(run_id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    acked_at REAL
);
CREATE INDEX IF NOT EXISTS run_events_by_run ON run_events(run_id, event_id);
CREATE INDEX IF NOT EXISTS run_events_pending ON run_events(kind, acked_at, event_id);
"""
