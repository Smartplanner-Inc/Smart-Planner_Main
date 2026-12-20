"""Shared fixtures.

Runs against SQLite by default. Set ``TEST_DATABASE_URL=postgresql://...`` to
run the same suite against PostgreSQL through psycopg 3 / psycopg_pool.
"""

import os
import sys
import tempfile
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(Path(__file__).resolve().parent))

_tmpdir = tempfile.mkdtemp(prefix="syllabix-tests-")
os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ["FLASK_ENV"] = "testing"
os.environ.pop("OPENAI_API_KEY", None)
if os.environ.get("TEST_DATABASE_URL"):
    os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]
else:
    os.environ.pop("DATABASE_URL", None)
    os.environ["DATABASE_PATH"] = os.path.join(_tmpdir, "test.db")

import app as app_module  # noqa: E402  (env must be configured first)
import db  # noqa: E402

CSRF = "test-csrf-token"


@pytest.fixture(scope="session")
def flask_app():
    app_module.app.config.update(TESTING=True)
    yield app_module.app
    db.close_pool()


@pytest.fixture
def app_ctx(flask_app):
    with flask_app.app_context():
        yield


@pytest.fixture
def make_user(flask_app):
    def _make(timezone_name="UTC"):
        username = f"u_{uuid.uuid4().hex[:10]}"
        with flask_app.app_context():
            conn = db.get_db()
            cur = conn.execute(
                "INSERT INTO users (username, email, password_hash, timezone) VALUES (?, ?, ?, ?)",
                (username, f"{username}@example.com", "x", timezone_name),
            )
            conn.commit()
            return cur.lastrowid
    return _make


class Client:
    """Test client logged in as one user, sending CSRF headers automatically."""

    def __init__(self, flask_app, user_id):
        self.raw = flask_app.test_client()
        self.user_id = user_id
        with self.raw.session_transaction() as sess:
            sess["user_id"] = user_id
            sess["username"] = f"user{user_id}"
            sess["csrf_token"] = CSRF

    def get(self, url, **kw):
        return self.raw.get(url, headers={"X-Requested-With": "XMLHttpRequest"}, **kw)

    def post(self, url, json=None, **kw):
        headers = {"X-CSRF-Token": CSRF, "X-Requested-With": "XMLHttpRequest"}
        headers.update(kw.pop("headers", {}))
        return self.raw.post(url, json=json, headers=headers, **kw)


@pytest.fixture
def client(flask_app, make_user):
    return Client(flask_app, make_user())


@pytest.fixture
def client_factory(flask_app, make_user):
    def _factory(timezone_name="UTC"):
        return Client(flask_app, make_user(timezone_name))
    return _factory


def query(flask_app, sql, params=()):
    with flask_app.app_context():
        return [dict(r) for r in db.get_db().execute(sql, params).fetchall()]


def execute(flask_app, sql, params=()):
    with flask_app.app_context():
        conn = db.get_db()
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.lastrowid
