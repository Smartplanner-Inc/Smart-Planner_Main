"""Revision undo/restore conflict detection, calendar sync protection and rebalance API."""

from datetime import datetime, timedelta, timezone

import pytest

import db
from conftest import execute, query
from services import revisions


def _ai_task_revision(client, title="Essay draft"):
    """Create a task via the AI accept-proposal path (records a revision)."""
    r = client.post("/planner/accept-proposal", json={
        "title": title, "subject": "English", "estimated_minutes": 90, "priority": 2, "due_date": "2030-01-10",
    })
    assert r.status_code == 201, r.get_json()
    return r.get_json()["task_id"], r.get_json()["revision_id"]


def test_undo_without_manual_edits_applies_cleanly(client, flask_app):
    task_id, rev_id = _ai_task_revision(client)
    check = client.get(f"/api/intelligence/revisions/{rev_id}/check").get_json()
    assert check["conflicts"] == [] and check["changes"] == 1

    r = client.post(f"/api/intelligence/revisions/{rev_id}/undo", json={})
    assert r.status_code == 200, r.get_json()
    assert query(flask_app, "SELECT is_deleted FROM planner_tasks WHERE id = ?", (task_id,))[0]["is_deleted"] == 1
    revs = client.get("/api/intelligence/revisions").get_json()["revisions"]
    assert revs[0]["id"] == rev_id and revs[0]["status"] == "undone"

    # Restore re-applies the AI version.
    r = client.post(f"/api/intelligence/revisions/{rev_id}/restore", json={})
    assert r.status_code == 200
    assert query(flask_app, "SELECT is_deleted FROM planner_tasks WHERE id = ?", (task_id,))[0]["is_deleted"] == 0


def test_manual_edit_after_ai_revision_is_flagged_as_conflict(client, flask_app):
    """3-way check: base (AI result) vs current (manual edit) vs target (pre-AI)."""
    task_id = client.post("/planner/add", json={
        "title": "Lab report", "estimated_minutes": 60, "priority": 2, "due_date": "2030-02-01",
    }).get_json()["task"]["id"]

    # An AI change to an existing task, recorded through the revision API.
    with flask_app.app_context():
        conn = db.get_db()
        rec = revisions.RevisionRecorder(conn, client.user_id, "rebalance", "AI moved deadline")
        before = rec.capture("task", task_id)
        conn.execute("UPDATE planner_tasks SET due_date = ?, estimated_minutes = ? WHERE id = ?",
                     ("2030-01-25", 120, task_id))
        rec.updated("task", task_id, before)
        rev_id = rec.finish()
        conn.commit()

    item = query(flask_app, "SELECT * FROM ai_revision_items WHERE revision_id = ?", (rev_id,))[0]
    assert item["before_checksum"] and item["after_checksum"] and item["before_checksum"] != item["after_checksum"]
    assert revisions.load_json(item["before_snapshot"])["due_date"] == "2030-02-01"
    assert revisions.load_json(item["after_snapshot"])["estimated_minutes"] == 120
    assert item["entity_updated_at"]

    # The student then edits the task manually in Planner.
    r = client.post(f"/planner/update/{task_id}", json={
        "title": "Lab report (final)", "estimated_minutes": 120, "priority": 1, "due_date": "2030-01-25",
    })
    assert r.status_code == 200

    # Undo must not silently overwrite the manual edit.
    r = client.post(f"/api/intelligence/revisions/{rev_id}/undo", json={})
    assert r.status_code == 409
    body = r.get_json()
    assert body["code"] == "REVISION_CONFLICT"
    conflict = body["conflicts"][0]
    assert conflict["entity_id"] == task_id
    assert {"title", "priority"} <= set(conflict["changed_fields"])
    assert conflict["current"]["title"] == "Lab report (final)"
    assert conflict["target"]["due_date"] == "2030-02-01"
    assert conflict["options"] == ["keep_manual", "overwrite"]
    # Nothing was written.
    row = query(flask_app, "SELECT title, due_date FROM planner_tasks WHERE id = ?", (task_id,))[0]
    assert row == {"title": "Lab report (final)", "due_date": "2030-01-25"}

    # Choose "keep manual edit".
    r = client.post(f"/api/intelligence/revisions/{rev_id}/undo",
                    json={"resolutions": {str(conflict["item_id"]): "keep_manual"}})
    assert r.status_code == 200 and r.get_json()["kept_manual"] == 1
    row = query(flask_app, "SELECT title, due_date FROM planner_tasks WHERE id = ?", (task_id,))[0]
    assert row == {"title": "Lab report (final)", "due_date": "2030-01-25"}
    status = query(flask_app, "SELECT status FROM ai_revisions WHERE id = ?", (rev_id,))[0]["status"]
    assert status == "partially_undone"


def test_conflict_overwrite_restores_snapshot(client, flask_app):
    task_id, rev_id = _ai_task_revision(client, "Read chapter 5")
    client.post(f"/planner/update/{task_id}", json={"title": "Read chapter 5 + notes", "estimated_minutes": 45})
    conflicts = client.post(f"/api/intelligence/revisions/{rev_id}/undo", json={}).get_json()["conflicts"]
    r = client.post(f"/api/intelligence/revisions/{rev_id}/undo",
                    json={"resolutions": {conflicts[0]["item_id"]: "overwrite"}})
    assert r.status_code == 200 and r.get_json()["changed"] == 1
    assert query(flask_app, "SELECT is_deleted FROM planner_tasks WHERE id = ?", (task_id,))[0]["is_deleted"] == 1


def test_revisions_are_user_scoped(client_factory):
    alice, bob = client_factory(), client_factory()
    _task, rev_id = _ai_task_revision(alice)
    assert bob.post(f"/api/intelligence/revisions/{rev_id}/undo", json={}).status_code == 404
    assert bob.get(f"/api/intelligence/revisions/{rev_id}/check").status_code == 404


def test_synced_study_block_undo_queues_remote_delete_not_orphan(client, flask_app):
    r = client.post("/api/calendar/apply-schedule", json={"blocks": [
        {"title": "Study", "date": "2030-03-01", "start_time": "09:00", "end_time": "10:00"},
    ]})
    event_id, rev_id = r.get_json()["event_ids"][0], r.get_json()["revision_id"]
    # Simulate a successful Google push of that block.
    execute(flask_app, "UPDATE events SET google_event_id = ?, sync_provider = 'google', sync_state = 'synced' WHERE id = ?",
            (f"g-{event_id}", event_id))

    r = client.post(f"/api/intelligence/revisions/{rev_id}/undo", json={})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["pending_calendar_sync"] == 1
    ev = query(flask_app, "SELECT is_deleted, sync_state, google_event_id FROM events WHERE id = ?", (event_id,))[0]
    assert ev == {"is_deleted": 1, "sync_state": "pending_delete", "google_event_id": f"g-{event_id}"}
    q = query(flask_app, "SELECT operation, status, external_event_id FROM calendar_sync_queue WHERE event_id = ?",
              (event_id,))
    assert q == [{"operation": "delete", "status": "pending", "external_event_id": f"g-{event_id}"}]

    # Restore before the sync ran: the pending delete is cancelled and replaced by an update.
    r = client.post(f"/api/intelligence/revisions/{rev_id}/restore", json={})
    assert r.status_code == 200
    statuses = {(row["operation"], row["status"]) for row in query(
        flask_app, "SELECT operation, status FROM calendar_sync_queue WHERE event_id = ?", (event_id,))}
    assert statuses == {("delete", "cancelled"), ("update", "pending")}
    assert query(flask_app, "SELECT is_deleted FROM events WHERE id = ?", (event_id,))[0]["is_deleted"] == 0


# ---------------------------------------------------------------------------
# Rebalance API
# ---------------------------------------------------------------------------

def _utc(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def test_rebalance_preview_apply_respects_calendar_and_records_revision(client_factory, flask_app):
    client = client_factory("America/New_York")
    tz_now = datetime.now(timezone.utc)
    prefs = client.post("/api/intelligence/preferences", json={
        "work_start": "08:00", "work_end": "22:00", "buffer_minutes": 15, "block_minutes": 60,
        "max_daily_minutes": 300, "horizon_days": 5,
    })
    assert prefs.status_code == 200, prefs.get_json()
    assert client.post("/api/intelligence/preferences", json={"buffer_minutes": 5}).status_code == 400

    due = (tz_now + timedelta(days=4)).date().isoformat()
    a = client.post("/planner/add", json={"title": "Read", "estimated_minutes": 60, "due_date": due}).get_json()["task"]["id"]
    b = client.post("/planner/add", json={"title": "Write", "estimated_minutes": 120, "due_date": due, "priority": 1}).get_json()["task"]["id"]
    client.post(f"/api/intelligence/tasks/{b}/dependencies", json={"depends_on": [a]})

    # A user event tomorrow (must stay untouched) and a hidden-calendar event.
    start = (tz_now + timedelta(days=1)).replace(hour=15, minute=0, second=0, microsecond=0)
    user_event = execute(flask_app, """INSERT INTO events (user_id, title, start_time, end_time, source)
                                       VALUES (?, 'Soccer practice', ?, ?, 'calendar')""",
                         (client.user_id, _utc(start), _utc(start + timedelta(hours=2))))
    cal = execute(flask_app, "INSERT INTO user_calendars (user_id, provider, external_id, name, is_hidden) VALUES (?, 'google', 'bdays', 'Birthdays', 1)",
                  (client.user_id,))
    assert client.get("/api/intelligence/calendars").get_json()["calendars"][0]["is_hidden"] == 1
    assert client.post(f"/api/intelligence/calendars/{cal}", json={"is_hidden": True}).status_code == 200

    r = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 300})
    assert r.status_code == 200, r.get_json()
    plan = r.get_json()
    assert plan["proposal_id"] and plan["best"] == "recommended" and plan["iterations"] > 0
    assert 0 <= plan["reward"] <= 1 and len(plan["options"][0]["day_metrics"]) == 5
    rec = plan["options"][0]
    a_end = max(blk["end"] for blk in rec["blocks"] if blk["task_id"] == a)
    b_start = min(blk["start"] for blk in rec["blocks"] if blk["task_id"] == b)
    assert a_end <= b_start  # prerequisite ordering survives the full pipeline

    r = client.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]})
    assert r.status_code == 200, r.get_json()
    applied = r.get_json()
    assert applied["created"] == len(rec["blocks"]) and applied["revision_id"]

    blocks = query(flask_app, "SELECT source, start_time, end_time FROM events WHERE user_id = ? AND source = 'syllabix' AND is_deleted = 0",
                   (client.user_id,))
    assert len(blocks) == len(rec["blocks"])
    ue = query(flask_app, "SELECT title, start_time, is_deleted FROM events WHERE id = ?", (user_event,))[0]
    assert ue == {"title": "Soccer practice", "start_time": _utc(start), "is_deleted": 0}
    for blk in blocks:  # no overlap with the user's event (+15 min buffer)
        assert blk["end_time"] <= _utc(start - timedelta(minutes=15)) or blk["start_time"] >= _utc(start + timedelta(hours=2, minutes=15))

    m = query(flask_app, "SELECT endpoint, mcts_iterations, reward_score FROM ai_request_metrics WHERE user_id = ? AND endpoint = 'rebalance'",
              (client.user_id,))
    assert m and m[0]["mcts_iterations"] == plan["iterations"] and m[0]["reward_score"] is not None

    # Second rebalance keeps the plan stable (minimal churn) and only touches study blocks.
    r2 = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 300}).get_json()
    applied2 = client.post("/api/intelligence/rebalance/apply", json={"proposal_id": r2["proposal_id"]}).get_json()
    assert applied2["kept"] >= 1
    assert query(flask_app, "SELECT is_deleted FROM events WHERE id = ?", (user_event,))[0]["is_deleted"] == 0

    # Undo the first rebalance -> no conflicts on rows the second run kept untouched? It may
    # conflict where run 2 moved blocks: those must be reported, never silently reverted.
    check = client.get(f"/api/intelligence/revisions/{applied['revision_id']}/check").get_json()
    moved_by_second = applied2["moved"] + applied2["removed"]
    assert len(check["conflicts"]) == moved_by_second


def test_rebalance_plan_goes_stale_when_calendar_changes(client, flask_app):
    due = (datetime.now(timezone.utc) + timedelta(days=3)).date().isoformat()
    client.post("/planner/add", json={"title": "Essay", "estimated_minutes": 60, "due_date": due})
    plan = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 200}).get_json()
    blk = plan["options"][0]["blocks"][0]
    execute(flask_app, "INSERT INTO events (user_id, title, start_time, end_time, source) VALUES (?, 'Dentist', ?, ?, 'calendar')",
            (client.user_id, blk["start_utc"], blk["end_utc"]))
    r = client.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]})
    assert r.status_code == 409 and r.get_json()["code"] == "PLAN_STALE"


def test_focus_velocity_scales_remaining_work(client, flask_app):
    done = client.post("/planner/add", json={"title": "Old task", "estimated_minutes": 60}).get_json()["task"]["id"]
    client.post(f"/planner/toggle/{done}", json={})
    for _ in range(3):
        execute(flask_app, """INSERT INTO focus_sessions (user_id, task_id, started_at, completed_at, duration_minutes, status)
                              VALUES (?, ?, ?, ?, 60, 'completed')""",
                (client.user_id, done, "2099-01-01T10:00:00Z", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
    velocity = client.get("/api/intelligence/preferences").get_json()["velocity"]
    assert velocity["samples"] == 1 and velocity["ratio"] > 1.0   # 180 actual vs 60 est, shrunk toward 1

    due = (datetime.now(timezone.utc) + timedelta(days=6)).date().isoformat()
    client.post("/planner/add", json={"title": "New task", "estimated_minutes": 100, "due_date": due})
    plan = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 200}).get_json()
    planned = sum(b["minutes"] for b in plan["options"][0]["blocks"])
    assert planned >= round(100 * velocity["ratio"]) - 5


def test_rebalance_with_no_tasks(client):
    r = client.post("/api/intelligence/rebalance", json={})
    assert r.status_code == 200 and r.get_json()["empty"] is True
