"""Regression smoke tests: existing routes keep working on SQLite and PostgreSQL."""

from datetime import datetime, timedelta, timezone

import db
from conftest import CSRF, query


def test_translate_sql_placeholders_and_literals():
    sql = "SELECT strftime('%H', x), '?' AS q FROM t WHERE a = ? AND b LIKE '50%' AND c = CURRENT_TIMESTAMP"
    out = db.translate_sql(sql)
    assert "strftime('%%H', x)" in out
    assert "'?' AS q" in out            # ? inside a literal is untouched
    assert "a = %s" in out
    assert "'50%%'" in out
    assert "CURRENT_TIMESTAMP" not in out and "to_char(now()" in out
    assert db.translate_sql("SELECT 'it''s ?' , ?") == "SELECT 'it''s ?' , %s"
    assert db.translate_sql("SELECT my_current_timestamp_col") == "SELECT my_current_timestamp_col"


def test_signup_login_logout(flask_app):
    c = flask_app.test_client()
    with c.session_transaction() as s:
        s["csrf_token"] = CSRF
    import uuid
    name = "s_" + uuid.uuid4().hex[:8]
    r = c.post("/signup", json={
        "username": name, "email": f"{name}@example.com", "password": "Sup3r$ecretPass!",
        "confirm_password": "Sup3r$ecretPass!", "terms_accepted": True, "timezone": "America/New_York",
    }, headers={"X-CSRF-Token": CSRF})
    assert r.status_code == 200, r.get_json()
    with c.session_transaction() as s:
        token = s["csrf_token"]
    assert c.post("/logout", headers={"X-CSRF-Token": token, "X-Requested-With": "XMLHttpRequest"}).status_code == 200
    with c.session_transaction() as s:
        s["csrf_token"] = CSRF
    r = c.post("/login", json={"username": name, "password": "Sup3r$ecretPass!"}, headers={"X-CSRF-Token": CSRF})
    assert r.status_code == 200


def test_planner_crud_and_batch(client):
    r = client.post("/planner/add", json={"title": "Lab report p1 tomorrow", "estimated_minutes": 45})
    assert r.status_code == 201, r.get_json()
    task = r.get_json()["task"]
    assert task["priority"] == 1 and task["due_date"]
    tid = task["id"]

    r = client.post("/planner/subtask/add", json={"parent_id": tid, "title": "Collect data"})
    assert r.status_code == 201

    r = client.post(f"/planner/update/{tid}", json={"title": "Lab report", "estimated_minutes": 60, "priority": 2})
    assert r.status_code == 200 and r.get_json()["task"]["estimated_minutes"] == 60

    assert client.post(f"/planner/toggle/{tid}", json={}).status_code == 200
    r = client.get("/planner?json=1")
    assert r.status_code == 200 and r.get_json()["tasks"][0]["subtasks"]

    r = client.post("/planner/batch", json={"action": "shift_today", "task_ids": [tid]})
    assert r.status_code == 200
    assert client.post(f"/planner/delete/{tid}").status_code == 200


def test_calendar_events_feed_and_apply(client):
    r = client.post("/api/calendar/events/add", json={
        "title": "Practice", "start_time": "2030-05-01T10:00", "end_time": "2030-05-01T11:00",
    })
    assert r.status_code == 201, r.get_json()
    eid = r.get_json()["event_id"]
    r = client.post(f"/api/calendar/events/update/{eid}", json={
        "title": "Practice!", "start_time": "2030-05-01T10:30", "end_time": "2030-05-01T11:30",
    })
    assert r.status_code == 200
    r = client.post("/api/calendar/events/add", json={
        "title": "Holiday", "start_time": "2030-05-02", "is_all_day": True,
    })
    assert r.status_code == 201

    r = client.get("/api/calendar/feed?start=2030-04-30T00:00:00Z&end=2030-05-03T00:00:00Z")
    assert r.status_code == 200
    titles = {e["title"] for e in r.get_json()["feed"]}
    assert {"Practice!", "Holiday"} <= titles

    r = client.post("/api/calendar/apply-schedule", json={"blocks": [
        {"title": "Study", "date": "2030-05-03", "start_time": "09:00", "end_time": "10:00"},
    ]})
    assert r.status_code == 201 and r.get_json()["revision_id"]
    assert client.post(f"/api/calendar/events/delete/{eid}").status_code == 200


def test_focus_session_achievements_and_pages(client, flask_app):
    t = client.post("/planner/add", json={"title": "Read ch 4", "estimated_minutes": 30}).get_json()["task"]
    r = client.post("/focus/start", json={"mode": "pomodoro", "task_id": t["id"]})
    assert r.status_code == 200, r.get_json()
    sid = r.get_json()["session_id"]
    # backdate the start so completion records real minutes
    started = (datetime.now(timezone.utc) - timedelta(minutes=26)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with flask_app.app_context():
        conn = db.get_db()
        conn.execute("UPDATE focus_sessions SET started_at = ? WHERE id = ?", (started, sid))
        conn.commit()
    r = client.post("/focus/complete", json={"session_id": sid})
    assert r.status_code == 200, r.get_json()

    earned = query(flask_app, "SELECT achievement_id FROM user_achievements WHERE user_id = ?", (client.user_id,))
    assert any(e["achievement_id"] == "first_session" for e in earned)

    for url in ("/dashboard", "/calendar", "/analytics", "/settings", "/ai", "/study", "/planner"):
        assert client.get(url).status_code == 200, url
    r = client.get("/api/analytics")
    assert r.status_code == 200 and r.get_json()["success"]
    assert client.get("/get_study_stats").status_code == 200
