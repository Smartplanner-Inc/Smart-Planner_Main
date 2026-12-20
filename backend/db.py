"""Database access layer for Syllabix.

Two backends share one call surface so every route works unchanged on both:

* **PostgreSQL** (production) when ``DATABASE_URL`` is a ``postgres://`` or
  ``postgresql://`` URL. Connections come from a ``psycopg_pool``
  ``ConnectionPool`` and use ``psycopg`` 3.
* **SQLite** (local development / zero-config) otherwise, at
  ``DATABASE_PATH``.

Application code keeps writing ``?`` placeholders and reading rows by column
name. :class:`PgConnection` translates the SQL for psycopg (``?`` -> ``%s``,
literal ``%`` -> ``%%``, ``CURRENT_TIMESTAMP`` -> the SQLite text format) and
emulates ``cursor.lastrowid`` with ``RETURNING id``.

Schema changes live in versioned files under ``backend/migrations/<dialect>/``
and are applied in order by :func:`run_migrations`, tracked in
``schema_migrations``. Migrations never drop user data.
"""

import os
import re
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path

import click
from flask import g, has_app_context

DATABASE = os.environ.get("DATABASE_PATH", str(Path(__file__).with_name("database.db")))
MIGRATIONS_DIR = Path(__file__).with_name("migrations")

_pool = None

# Tables whose primary key is a generated integer ``id``; INSERTs into these get
# ``RETURNING id`` appended on PostgreSQL so ``cursor.lastrowid`` keeps working.
_ID_TABLES = {
    "users", "planner_tasks", "focus_sessions", "events", "ai_request_log",
    "chat_threads", "chat_messages", "user_calendars", "ai_revisions",
    "ai_revision_items", "ai_proposals", "ai_request_metrics",
    "calendar_sync_queue",
}
_INSERT_RE = re.compile(r"^\s*INSERT\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)
_PG_NOW_TEXT = "to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')"


def utc_now_text():
    """UTC 'YYYY-MM-DD HH:MM:SS'. Bind it as a parameter (instead of the SQL
    keyword CURRENT_TIMESTAMP) when writing v2 TIMESTAMPTZ columns: psycopg
    sends str as an untyped literal, so PostgreSQL casts it to the column type
    while SQLite stores the same text it always has."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def database_url():
    return os.environ.get("DATABASE_URL", "").strip()


def is_postgres():
    url = database_url()
    return url.startswith("postgres://") or url.startswith("postgresql://")


def dialect():
    return "postgres" if is_postgres() else "sqlite"


# ---------------------------------------------------------------------------
# PostgreSQL adapter
# ---------------------------------------------------------------------------

def translate_sql(sql):
    """Translate SQLite-flavoured SQL to psycopg's paramstyle.

    Outside single-quoted literals: ``?`` becomes ``%s`` and the bare keyword
    ``CURRENT_TIMESTAMP`` becomes a UTC text timestamp matching SQLite's
    ``YYYY-MM-DD HH:MM:SS`` format (legacy timestamp columns are TEXT). Every
    literal ``%`` is doubled so psycopg does not treat it as a placeholder.
    """
    out = []
    i = 0
    n = len(sql)
    in_string = False
    while i < n:
        ch = sql[i]
        if in_string:
            if ch == "'":
                if i + 1 < n and sql[i + 1] == "'":
                    out.append("''")
                    i += 2
                    continue
                in_string = False
            out.append("%%" if ch == "%" else ch)
            i += 1
            continue
        if ch == "'":
            in_string = True
            out.append(ch)
        elif ch == "?":
            out.append("%s")
        elif ch == "%":
            out.append("%%")
        elif (
            ch in "Cc"
            and sql[i:i + 17].upper() == "CURRENT_TIMESTAMP"
            and (i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == "_"))
            and (i + 17 >= n or not (sql[i + 17].isalnum() or sql[i + 17] == "_"))
        ):
            out.append(_PG_NOW_TEXT.replace("%", "%%"))
            i += 17
            continue
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _normalize_value(value):
    # SQLite hands back TEXT for every timestamp; keep that contract on PG.
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.isoformat()
    return value


class Row(dict):
    """dict row that also supports positional access like ``sqlite3.Row``."""

    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


def _row_factory(cursor):
    names = [col.name for col in cursor.description] if cursor.description else []

    def make_row(values):
        return Row(zip(names, (_normalize_value(v) for v in values)))

    return make_row


class PgCursor:
    def __init__(self, conn):
        self._conn = conn
        self._cur = conn.cursor(row_factory=_row_factory)
        self.lastrowid = None
        self._prefetched = None

    def execute(self, sql, params=()):
        self._prefetched = None
        self.lastrowid = None
        match = _INSERT_RE.match(sql)
        wants_id = (
            match is not None
            and match.group(1).lower() in _ID_TABLES
            and "RETURNING" not in sql.upper()
        )
        text = translate_sql(sql)
        if wants_id:
            text = text.rstrip().rstrip(";") + " RETURNING id"
        self._cur.execute(text, tuple(params) if params is not None else None)
        if wants_id:
            row = self._cur.fetchone()
            self.lastrowid = row["id"] if row else None
        return self

    def executemany(self, sql, seq):
        self._cur.executemany(translate_sql(sql), [tuple(p) for p in seq])
        return self

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    def __iter__(self):
        return iter(self.fetchall())

    @property
    def rowcount(self):
        return self._cur.rowcount


class PgConnection:
    """Wraps a pooled psycopg connection with the sqlite3-style API."""

    dialect = "postgres"

    def __init__(self, raw):
        self.raw = raw

    def cursor(self):
        return PgCursor(self.raw)

    def execute(self, sql, params=()):
        return self.cursor().execute(sql, params)

    def executemany(self, sql, seq):
        return self.cursor().executemany(sql, seq)

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        pass  # returned to the pool by close_db()


def _configure_pg(conn):
    conn.execute("SET TIME ZONE 'UTC'")
    conn.commit()


def get_pool():
    global _pool
    if _pool is None:
        from psycopg_pool import ConnectionPool

        _pool = ConnectionPool(
            conninfo=database_url(),
            min_size=int(os.environ.get("DB_POOL_MIN", "1")),
            max_size=int(os.environ.get("DB_POOL_MAX", "10")),
            timeout=float(os.environ.get("DB_POOL_TIMEOUT", "10")),
            configure=_configure_pg,
            open=True,
        )
    return _pool


def close_pool():
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


# ---------------------------------------------------------------------------
# Connection helpers
# ---------------------------------------------------------------------------

def _sqlite_connect():
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _connect():
    """Open a standalone connection (used outside requests and in migrations)."""
    if is_postgres():
        raw = get_pool().getconn()
        return PgConnection(raw)
    return _sqlite_connect()


def _release(conn):
    if isinstance(conn, PgConnection):
        try:
            conn.raw.rollback()
        except Exception:
            pass
        get_pool().putconn(conn.raw)
    else:
        conn.close()


def get_db():
    if not has_app_context():
        raise RuntimeError("get_db() requires an application context")
    if "db" not in g:
        g.db = _connect()
    return g.db


def close_db(e=None):
    connection = g.pop("db", None)
    if connection is not None:
        _release(connection)


def conn_dialect(conn):
    return "postgres" if isinstance(conn, PgConnection) else "sqlite"


# ---------------------------------------------------------------------------
# Migrations
# ---------------------------------------------------------------------------

def _split_sqlite_script(script):
    statements, buffer = [], ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            if buffer.strip():
                statements.append(buffer.strip())
            buffer = ""
    if buffer.strip() and not all(
        part.strip().startswith("--") or not part.strip() for part in buffer.splitlines()
    ):
        statements.append(buffer.strip())
    return statements


def migration_files(kind=None):
    folder = MIGRATIONS_DIR / (kind or dialect())
    return sorted(p for p in folder.glob("*.sql") if re.match(r"^\d{4}_", p.name))


def run_migrations():
    """Apply every pending versioned migration for the active backend.

    Each file runs in its own transaction and is recorded in
    ``schema_migrations``. The baseline uses ``IF NOT EXISTS`` so it is safe on
    databases created by the pre-migration ``init_db``.
    """
    applied_now = []
    if is_postgres():
        conn = _connect()
        raw = conn.raw
        try:
            raw.execute(
                """CREATE TABLE IF NOT EXISTS schema_migrations (
                       version TEXT PRIMARY KEY,
                       applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"""
            )
            raw.commit()
            # Serialise concurrent workers (gunicorn) racing to migrate.
            with raw.transaction():
                raw.execute("SELECT pg_advisory_xact_lock(724519)")
                done = {r[0] for r in raw.execute("SELECT version FROM schema_migrations").fetchall()}
                for path in migration_files("postgres"):
                    version = path.stem
                    if version in done:
                        continue
                    raw.execute(path.read_text(encoding="utf-8"))
                    raw.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (version,))
                    applied_now.append(version)
        finally:
            _release(conn)
        return applied_now

    conn = sqlite3.connect(DATABASE, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS schema_migrations (
                   version TEXT PRIMARY KEY,
                   applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"""
        )
        done = {r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
        for path in migration_files("sqlite"):
            version = path.stem
            if version in done:
                continue
            conn.execute("BEGIN IMMEDIATE")
            try:
                # Re-check inside the write lock in case another worker won.
                if conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = ?", (version,)
                ).fetchone():
                    conn.execute("COMMIT")
                    continue
                for statement in _split_sqlite_script(path.read_text(encoding="utf-8")):
                    conn.execute(statement)
                conn.execute("INSERT INTO schema_migrations (version) VALUES (?)", (version,))
                conn.execute("COMMIT")
                applied_now.append(version)
            except Exception:
                conn.execute("ROLLBACK")
                raise
    finally:
        conn.close()
    return applied_now


def init_db():
    """Bring the schema up to date and seed reference data.

    Safe to call on every start: migrations are tracked and idempotent, and
    achievements are upserted. UTC is the storage policy for timestamps;
    date-only deadlines remain ``YYYY-MM-DD`` strings and ``due_date`` NULL
    means the task is unscheduled.
    """
    run_migrations()
    connection = _connect()
    try:
        insert_achievements(connection)
        connection.commit()
    finally:
        _release(connection)


def insert_achievements(conn):
    achievements = [
        # Session Count Milestones (10)
        ("first_session", "First Step", "Complete your first focus session", "🎉", "sessions", 1),
        ("sessions_5", "Getting Started", "Complete 5 focus sessions", "📘", "sessions", 5),
        ("sessions_10", "Building Momentum", "Complete 10 focus sessions", "📗", "sessions", 10),
        ("sessions_25", "Dedicated Student", "Complete 25 focus sessions", "📙", "sessions", 25),
        ("sessions_50", "Scholar", "Complete 50 focus sessions", "📚", "sessions", 50),
        ("sessions_75", "Knowledge Seeker", "Complete 75 focus sessions", "🎓", "sessions", 75),
        ("sessions_100", "Master Student", "Complete 100 focus sessions", "🏆", "sessions", 100),
        ("sessions_150", "Focus Veteran", "Complete 150 focus sessions", "🎖️", "sessions", 150),
        ("sessions_200", "Grandmaster", "Complete 200 focus sessions", "👑", "sessions", 200),
        ("sessions_500", "Legendary Scholar", "Complete 500 focus sessions", "🌟", "sessions", 500),

        # Total Minutes Logged (10)
        ("mins_30", "Half Hour Focus", "Log 30 total minutes of focus time", "⏱️", "minutes", 30),
        ("mins_100", "Century Club", "Log 100 total minutes of focus time", "⌚", "minutes", 100),
        ("mins_300", "Time Master", "Log 300 total minutes (5 hours) of focus time", "🕒", "minutes", 300),
        ("mins_600", "Ten Hour Club", "Log 600 total minutes (10 hours) of focus time", "⏳", "minutes", 600),
        ("mins_1200", "Day of Focus", "Log 1,200 total minutes (20 hours) of focus time", "💡", "minutes", 1200),
        ("mins_3000", "Fifty Hours", "Log 3,000 total minutes (50 hours) of focus time", "🎯", "minutes", 3000),
        ("mins_6000", "Centurion", "Log 6,000 total minutes (100 hours) of focus time", "🚀", "minutes", 6000),
        ("mins_12000", "Time Lord", "Log 12,000 total minutes (200 hours) of focus time", "🌌", "minutes", 12000),
        ("mins_30000", "Focus Sage", "Log 30,000 total minutes (500 hours) of focus time", "🧙‍♂️", "minutes", 30000),
        ("mins_60000", "1,000 Hour Master", "Log 60,000 total minutes (1,000 hours) of focus time", "💎", "minutes", 60000),

        # Streak Milestones (7)
        ("streak_2", "Duo", "Maintain a 2-day study streak", "🔥", "streak", 2),
        ("streak_3", "Building Habits", "Maintain a 3-day study streak", "🔥", "streak", 3),
        ("streak_7", "Unstoppable", "Maintain a 7-day study streak", "⚡", "streak", 7),
        ("streak_14", "Two Weeks Strong", "Maintain a 14-day study streak", "💪", "streak", 14),
        ("streak_30", "Monthly Consistency", "Maintain a 30-day study streak", "🗓️", "streak", 30),
        ("streak_60", "Iron Will", "Maintain a 60-day study streak", "🛡️", "streak", 60),
        ("streak_100", "Centennial Streak", "Maintain a 100-day study streak", "🌋", "streak", 100),

        # Mode Specific Challenges (8)
        ("pomo_1", "Pomodoro Novice", "Complete 1 Pomodoro session", "🍅", "pomodoro", 1),
        ("pomo_10", "Pomodoro Pro", "Complete 10 Pomodoro sessions", "🍅", "pomodoro", 10),
        ("pomo_50", "Pomodoro Master", "Complete 50 Pomodoro sessions", "🍅", "pomodoro", 50),
        ("deep_1", "Deep Thinker", "Complete 1 Deep Work session", "🧠", "deepwork", 1),
        ("deep_10", "Deep Explorer", "Complete 10 Deep Work sessions", "🧠", "deepwork", 10),
        ("quick_10", "Speed Learner", "Complete 10 Quick Burst sessions", "⚡", "quickburst", 10),
        ("exam_10", "Exam Warrior", "Complete 10 Exam Crunch sessions", "📖", "examcrunch", 10),
        ("exam_25", "Exam Conqueror", "Complete 25 Exam Crunch sessions", "🎓", "examcrunch", 25),

        # Daily Peak Milestones (5)
        ("daily_60", "Hour of Power", "Log 60+ focus minutes in a single day", "⚡", "dailyminutes", 60),
        ("daily_180", "Marathoner", "Log 180+ focus minutes (3 hrs) in a single day", "🏃", "dailyminutes", 180),
        ("daily_300", "Iron Focus", "Log 300+ focus minutes (5 hrs) in a single day", "🏋️", "dailyminutes", 300),
        ("daily_sessions_5", "High Output", "Complete 5+ focus sessions in a single day", "📊", "dailysessions", 5),
        ("daily_sessions_10", "Session Machine", "Complete 10+ focus sessions in a single day", "🤖", "dailysessions", 10),

        # Time-of-Day Challenges (4)
        ("early_1", "Early Bird", "Complete a focus session before 8:00 AM", "🌅", "early", 1),
        ("early_5", "Morning Routine", "Complete 5 focus sessions before 8:00 AM", "☕", "early", 5),
        ("night_1", "Night Owl", "Complete a focus session after 10:00 PM", "🌙", "night", 1),
        ("night_5", "Midnight Oil", "Complete 5 focus sessions after 10:00 PM", "🦉", "night", 5),

        # Tasks Created in Planner (4)
        ("first_task", "Getting Started", "Create your first task in the planner", "🎯", "tasks", 1),
        ("planner_5", "Task Organizer", "Create 5 active tasks in the planner", "📋", "tasks", 5),
        ("planner_pro", "Master Planner", "Create 10 active tasks in the planner", "📑", "tasks", 10),
        ("planner_50", "Planner Overlord", "Create 50 active tasks in the planner", "🗂️", "tasks", 50),

        # Account Longevity (2)
        ("account_1", "Welcome Aboard", "Have an active account for 1 day", "🌱", "account_age", 1),
        ("account_30", "One Month Veteran", "Have an active account for 30 days", "🌳", "account_age", 30),
    ]

    conn.executemany(
        """INSERT INTO achievements
           (id, title, description, icon, requirement_type, requirement_value)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
               title = excluded.title,
               description = excluded.description,
               icon = excluded.icon,
               requirement_type = excluded.requirement_type,
               requirement_value = excluded.requirement_value""",
        achievements,
    )


@click.command("init-db")
def init_db_command():
    """Apply pending migrations (non-destructive) and seed reference data."""
    init_db()
    click.echo(f"Database schema is up to date ({dialect()}).")


@click.command("db-migrate")
def db_migrate_command():
    """Apply pending versioned SQL migrations."""
    applied = run_migrations()
    click.echo("Applied: " + (", ".join(applied) if applied else "nothing (up to date)"))


def init_app(app):
    """Registers database teardown hooks and CLI commands with Flask."""
    app.teardown_appcontext(close_db)
    app.cli.add_command(init_db_command)
    app.cli.add_command(db_migrate_command)


if __name__ == "__main__":
    init_db()
    print("Database initialized successfully.")
