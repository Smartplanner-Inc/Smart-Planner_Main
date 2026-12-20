-- 0002_intelligence_v2 (SQLite twin of migrations/postgres/0002_intelligence_v2.sql)
-- Same tables/columns; TIMESTAMPTZ -> TEXT (UTC), JSONB -> TEXT (JSON).
-- Runs exactly once (tracked in schema_migrations) inside one transaction.
-- Additive only.

CREATE TABLE IF NOT EXISTS user_schedule_prefs (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    work_start TEXT NOT NULL DEFAULT '09:00',
    work_end TEXT NOT NULL DEFAULT '21:00',
    work_days TEXT NOT NULL DEFAULT '0,1,2,3,4,5,6',
    peak_start TEXT NOT NULL DEFAULT '09:00',
    peak_end TEXT NOT NULL DEFAULT '12:00',
    buffer_minutes INTEGER NOT NULL DEFAULT 15 CHECK (buffer_minutes >= 10),
    block_minutes INTEGER NOT NULL DEFAULT 50 CHECK (block_minutes BETWEEN 15 AND 180),
    max_daily_minutes INTEGER NOT NULL DEFAULT 240 CHECK (max_daily_minutes BETWEEN 30 AND 960),
    horizon_days INTEGER NOT NULL DEFAULT 14 CHECK (horizon_days BETWEEN 1 AND 60),
    semester_start_date TEXT DEFAULT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS user_calendars (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    provider TEXT NOT NULL DEFAULT 'local'
        CHECK (provider IN ('local', 'google', 'outlook', 'icloud')),
    external_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT 'Calendar',
    is_hidden INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (user_id, provider, external_id)
);

ALTER TABLE events ADD COLUMN calendar_id INTEGER
    REFERENCES user_calendars(id) ON DELETE SET NULL;
ALTER TABLE events ADD COLUMN transparency TEXT NOT NULL DEFAULT 'opaque';
ALTER TABLE events ADD COLUMN sync_provider TEXT DEFAULT NULL;
ALTER TABLE events ADD COLUMN external_event_id TEXT DEFAULT NULL;
ALTER TABLE events ADD COLUMN sync_state TEXT NOT NULL DEFAULT 'local';

UPDATE events
   SET sync_provider = 'google', sync_state = 'synced'
 WHERE google_event_id IS NOT NULL AND sync_provider IS NULL;

CREATE INDEX IF NOT EXISTS idx_events_user_source ON events(user_id, source, is_deleted);
CREATE INDEX IF NOT EXISTS idx_events_calendar ON events(calendar_id);

ALTER TABLE planner_tasks ADD COLUMN difficulty INTEGER NOT NULL DEFAULT 2
    CHECK (difficulty BETWEEN 1 AND 3);
ALTER TABLE planner_tasks ADD COLUMN origin TEXT NOT NULL DEFAULT 'manual';

CREATE TABLE IF NOT EXISTS task_dependencies (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    task_id INTEGER NOT NULL REFERENCES planner_tasks(id) ON DELETE CASCADE,
    depends_on_task_id INTEGER NOT NULL REFERENCES planner_tasks(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (task_id, depends_on_task_id),
    CHECK (task_id <> depends_on_task_id)
);
CREATE INDEX IF NOT EXISTS idx_task_deps_user ON task_dependencies(user_id);

CREATE TABLE IF NOT EXISTS chat_threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL DEFAULT 'New conversation',
    is_archived INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_chat_threads_user ON chat_threads(user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id INTEGER NOT NULL REFERENCES chat_threads(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL DEFAULT '',
    payload TEXT DEFAULT NULL,
    status TEXT NOT NULL DEFAULT 'complete'
        CHECK (status IN ('complete', 'refused', 'error', 'partial')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_chat_messages_thread ON chat_messages(thread_id, id);

CREATE TABLE IF NOT EXISTS ai_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('rebalance', 'ingest')),
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    consumed_at TEXT DEFAULT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_proposals_user ON ai_proposals(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS ai_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'applied'
        CHECK (status IN ('applied', 'undone', 'partially_undone')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    reverted_at TEXT DEFAULT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_revisions_user ON ai_revisions(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS ai_revision_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    revision_id INTEGER NOT NULL REFERENCES ai_revisions(id) ON DELETE CASCADE,
    entity_type TEXT NOT NULL CHECK (entity_type IN ('task', 'event', 'dependency')),
    entity_id INTEGER NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('create', 'update', 'delete')),
    before_snapshot TEXT DEFAULT NULL,
    after_snapshot TEXT DEFAULT NULL,
    before_checksum TEXT DEFAULT NULL,
    after_checksum TEXT DEFAULT NULL,
    entity_updated_at TEXT DEFAULT NULL,
    state TEXT NOT NULL DEFAULT 'applied'
        CHECK (state IN ('applied', 'reverted', 'kept_manual'))
);
CREATE INDEX IF NOT EXISTS idx_ai_revision_items_rev ON ai_revision_items(revision_id);

CREATE TABLE IF NOT EXISTS calendar_sync_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    event_id INTEGER DEFAULT NULL REFERENCES events(id) ON DELETE SET NULL,
    provider TEXT NOT NULL,
    external_event_id TEXT NOT NULL,
    operation TEXT NOT NULL CHECK (operation IN ('update', 'delete')),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'done', 'failed', 'cancelled')),
    revision_id INTEGER DEFAULT NULL REFERENCES ai_revisions(id) ON DELETE SET NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT DEFAULT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    processed_at TEXT DEFAULT NULL
);
CREATE INDEX IF NOT EXISTS idx_sync_queue_pending
    ON calendar_sync_queue(user_id, provider, status);

CREATE TABLE IF NOT EXISTS ai_request_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    endpoint TEXT NOT NULL,
    model TEXT DEFAULT NULL,
    status TEXT NOT NULL,
    error_code TEXT DEFAULT NULL,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER DEFAULT NULL,
    completion_tokens INTEGER DEFAULT NULL,
    total_tokens INTEGER DEFAULT NULL,
    mcts_iterations INTEGER DEFAULT NULL,
    reward_score REAL DEFAULT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_ai_metrics_user_time ON ai_request_metrics(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ai_metrics_endpoint ON ai_request_metrics(endpoint, created_at DESC);
