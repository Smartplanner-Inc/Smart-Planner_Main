"""Google sync drains the reconciliation queue and imports transparency/calendars."""

from types import SimpleNamespace
from uuid import uuid4

import calendar_sync
from conftest import execute, query


RUN = uuid4().hex[:8]


def gid(name):
    """google_event_id is globally unique; keep ids unique across runs on a shared Postgres DB."""
    return f"{name}-{RUN}"


class FakeResponse(SimpleNamespace):
    def json(self):
        return self.body


def test_google_sync_processes_queue_and_imports_transparency(client, flask_app, monkeypatch):
    monkeypatch.setattr(calendar_sync, "GOOGLE_CLIENT_ID", "id")
    monkeypatch.setattr(calendar_sync, "GOOGLE_CLIENT_SECRET", "secret")
    monkeypatch.setattr(calendar_sync, "GOOGLE_REDIRECT_URI", "http://localhost/cb")
    uid = client.user_id
    execute(flask_app, """INSERT INTO google_calendar_accounts (user_id, access_token, refresh_token, token_expiry)
                          VALUES (?, 'tok', 'ref', '2999-01-01T00:00:00+00:00')""", (uid,))

    moved = execute(flask_app, """INSERT INTO events (user_id, title, start_time, end_time, source, google_event_id,
                                       sync_provider, sync_state)
                                  VALUES (?, 'Study: Essay', '2030-01-02 15:00:00', '2030-01-02 16:00:00', 'syllabix',
                                          ?, 'google', 'pending_update')""", (uid, gid("g-moved")))
    removed = execute(flask_app, """INSERT INTO events (user_id, title, start_time, end_time, source, google_event_id,
                                         sync_provider, sync_state, is_deleted)
                                    VALUES (?, 'Study: Old', '2030-01-03 15:00:00', '2030-01-03 16:00:00', 'syllabix',
                                            ?, 'google', 'pending_delete', 1)""", (uid, gid("g-removed")))
    for event_id, ext, op in ((moved, gid("g-moved"), "update"), (removed, gid("g-removed"), "delete")):
        execute(flask_app, """INSERT INTO calendar_sync_queue (user_id, event_id, provider, external_event_id, operation)
                              VALUES (?, ?, 'google', ?, ?)""", (uid, event_id, ext, op))
    fresh = execute(flask_app, """INSERT INTO events (user_id, title, start_time, end_time, source)
                                  VALUES (?, 'Study: New', '2030-01-04 15:00:00', '2030-01-04 16:00:00', 'syllabix')""",
                    (uid,))

    calls = []
    google_items = [
        {"id": gid("g-holiday"), "summary": "Holiday", "status": "confirmed", "transparency": "transparent",
         "start": {"date": "2030-01-06"}, "end": {"date": "2030-01-07"}},
        # After a successful PATCH, Google returns the patched times.
        {"id": gid("g-moved"), "summary": "Study: Essay", "status": "confirmed",
         "start": {"dateTime": "2030-01-02T15:00:00Z"}, "end": {"dateTime": "2030-01-02T16:00:00Z"}},
    ]

    def fake_get(url, **kw):
        calls.append(("GET", url))
        return FakeResponse(status_code=200, body={"items": google_items}, text="")

    def fake_patch(url, json=None, **kw):
        calls.append(("PATCH", url, json))
        return FakeResponse(status_code=200, body={"id": url.rsplit("/", 1)[-1]}, text="")

    def fake_delete(url, **kw):
        calls.append(("DELETE", url))
        return FakeResponse(status_code=204, body={}, text="")

    def fake_post(url, json=None, **kw):
        calls.append(("POST", url, json))
        return FakeResponse(status_code=200, body={"id": gid("g-new")}, text="")

    monkeypatch.setattr(calendar_sync.requests, "get", fake_get)
    monkeypatch.setattr(calendar_sync.requests, "patch", fake_patch)
    monkeypatch.setattr(calendar_sync.requests, "delete", fake_delete)
    monkeypatch.setattr(calendar_sync.requests, "post", fake_post)

    r = client.post("/api/calendar/google/sync", json={})
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["reconciled_updates"] == 1 and body["reconciled_deletes"] == 1

    # Queue processed before the pull; PATCH carried the local (moved) times.
    kinds = [c[0] for c in calls]
    assert kinds.index("PATCH") < kinds.index("GET") and kinds.index("DELETE") < kinds.index("GET")
    patch = next(c for c in calls if c[0] == "PATCH")
    assert patch[2]["start"]["dateTime"] == "2030-01-02T15:00:00Z"
    assert query(flask_app, "SELECT status FROM calendar_sync_queue WHERE user_id = ? ORDER BY id", (uid,)) == [
        {"status": "done"}, {"status": "done"}]

    ev = {r["id"]: r for r in query(flask_app, "SELECT * FROM events WHERE user_id = ?", (uid,))}
    assert ev[moved]["sync_state"] == "synced" and ev[moved]["start_time"] == "2030-01-02 15:00:00"
    assert ev[removed]["google_event_id"] is None and ev[removed]["is_deleted"] == 1   # no orphan, no resurrection
    assert ev[fresh]["google_event_id"] == gid("g-new") and ev[fresh]["sync_state"] == "synced"  # study block pushed
    holiday = next(e for e in ev.values() if e["google_event_id"] == gid("g-holiday"))
    assert holiday["transparency"] == "transparent" and holiday["calendar_id"]
    cal = query(flask_app, "SELECT provider, external_id FROM user_calendars WHERE user_id = ?", (uid,))
    assert cal == [{"provider": "google", "external_id": "primary"}]

    # Our own study block must not be mirrored as a new planner task.
    titles = [t["title"] for t in query(flask_app, "SELECT title FROM planner_tasks WHERE user_id = ?", (uid,))]
    assert "Study: Essay" not in titles


def test_failed_remote_update_stays_pending_and_local_change_wins(client, flask_app, monkeypatch):
    monkeypatch.setattr(calendar_sync, "GOOGLE_CLIENT_ID", "id")
    monkeypatch.setattr(calendar_sync, "GOOGLE_CLIENT_SECRET", "secret")
    monkeypatch.setattr(calendar_sync, "GOOGLE_REDIRECT_URI", "http://localhost/cb")
    uid = client.user_id
    execute(flask_app, """INSERT INTO google_calendar_accounts (user_id, access_token, refresh_token, token_expiry)
                          VALUES (?, 'tok', 'ref', '2999-01-01T00:00:00+00:00')""", (uid,))
    moved = execute(flask_app, """INSERT INTO events (user_id, title, start_time, end_time, source, google_event_id,
                                       sync_provider, sync_state)
                                  VALUES (?, 'Study: Essay', '2030-01-02 15:00:00', '2030-01-02 16:00:00', 'syllabix',
                                          ?, 'google', 'pending_update')""", (uid, gid("g-moved2")))
    execute(flask_app, """INSERT INTO calendar_sync_queue (user_id, event_id, provider, external_event_id, operation)
                          VALUES (?, ?, 'google', ?, 'update')""", (uid, moved, gid("g-moved2")))

    stale = [{"id": gid("g-moved2"), "summary": "Study: Essay", "status": "confirmed",
              "start": {"dateTime": "2030-01-01T09:00:00Z"}, "end": {"dateTime": "2030-01-01T10:00:00Z"}}]
    monkeypatch.setattr(calendar_sync.requests, "get",
                        lambda url, **kw: FakeResponse(status_code=200, body={"items": stale}, text=""))
    monkeypatch.setattr(calendar_sync.requests, "patch",
                        lambda url, **kw: FakeResponse(status_code=503, body={}, text="busy"))

    body = client.post("/api/calendar/google/sync", json={}).get_json()
    assert body["reconcile_failures"] == 1
    q = query(flask_app, "SELECT status, attempts, last_error FROM calendar_sync_queue WHERE event_id = ?", (moved,))
    assert q == [{"status": "pending", "attempts": 1, "last_error": "HTTP 503"}]
    ev = query(flask_app, "SELECT start_time, sync_state FROM events WHERE id = ?", (moved,))[0]
    assert ev == {"start_time": "2030-01-02 15:00:00", "sync_state": "pending_update"}  # not clobbered
