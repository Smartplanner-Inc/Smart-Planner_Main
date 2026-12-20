"""Apply an MCTS schedule option to the database as a revision.

Only Syllabix/Terra study blocks (``events.source`` in STUDY_BLOCK_SOURCES)
are ever created, moved or soft-deleted here. User calendar events are read
only. Blocks are matched per task so unchanged blocks are kept (minimal churn)
and moved blocks reuse their event row (so a synced event is patched remotely
rather than deleted and re-created).
"""

from datetime import datetime, timezone

from services.revisions import RevisionRecorder, queue_event_sync
from services.scheduling_data import STUDY_BLOCK_SOURCES, parse_event_time, user_tz


class StalePlanError(Exception):
    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details or []


def _busy_now(conn, user_id, lo, hi, tz):
    placeholders = ",".join("?" for _ in STUDY_BLOCK_SOURCES)
    rows = conn.execute(
        f"""SELECT e.id, e.title, e.start_time, e.end_time, e.is_all_day, e.transparency,
                   COALESCE(c.is_hidden, 0) AS hidden
              FROM events e
              LEFT JOIN user_calendars c ON c.id = e.calendar_id
             WHERE e.user_id = ? AND e.is_deleted = 0
               AND e.source NOT IN ({placeholders})
               AND e.end_time >= ? AND e.start_time < ?""",
        (user_id, *STUDY_BLOCK_SOURCES, lo, hi),
    ).fetchall()
    out = []
    for r in rows:
        if r["hidden"] or (r["transparency"] or "opaque") == "transparent":
            continue
        try:
            s = parse_event_time(r["start_time"], r["is_all_day"], tz)
            e = parse_event_time(r["end_time"], r["is_all_day"], tz)
        except ValueError:
            continue
        if s and e:
            out.append((s, e, r["title"]))
    return out


def apply_option(conn, user_id, option, now=None):
    """Write ``option['blocks']`` as study blocks. Returns a summary dict.

    Raises StalePlanError if the calendar changed so a block now overlaps a
    busy event, or a task is gone/completed. Caller commits.
    """
    tz = user_tz(conn, user_id)
    now = now or datetime.now(timezone.utc)
    now_utc = now.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    blocks = option.get("blocks") or []

    task_ids = sorted({int(b["task_id"]) for b in blocks})
    if task_ids:
        marks = ",".join("?" for _ in task_ids)
        live = {
            r["id"]: r for r in conn.execute(
                f"""SELECT id, title FROM planner_tasks
                     WHERE user_id = ? AND is_deleted = 0 AND completed = 0 AND id IN ({marks})""",
                (user_id, *task_ids),
            ).fetchall()
        }
    else:
        live = {}
    gone = [tid for tid in task_ids if tid not in live]
    if gone:
        raise StalePlanError("Some tasks changed since this plan was generated.", gone)

    if blocks:
        lo = min(b["start_utc"] for b in blocks)[:10]
        hi = max(b["end_utc"] for b in blocks)[:10] + " 23:59:59"
        busy = _busy_now(conn, user_id, lo, hi, tz)
        clashes = []
        for b in blocks:
            s = datetime.fromisoformat(b["start"])
            e = datetime.fromisoformat(b["end"])
            for bs, be, title in busy:
                if s < be and bs < e:
                    clashes.append({"block": b["title"], "event": title, "start": b["start"]})
                    break
        if clashes:
            raise StalePlanError("Your calendar changed since this plan was generated.", clashes)

    marks = ",".join("?" for _ in STUDY_BLOCK_SOURCES)
    existing = [dict(r) for r in conn.execute(
        f"""SELECT id, planner_task_id, title, start_time, end_time
              FROM events
             WHERE user_id = ? AND is_deleted = 0 AND source IN ({marks})
               AND planner_task_id IS NOT NULL AND start_time >= ?
             ORDER BY start_time""",
        (user_id, *STUDY_BLOCK_SOURCES, now_utc),
    ).fetchall()]

    recorder = RevisionRecorder(conn, user_id, "rebalance", f"Rebalanced schedule ({option.get('label', 'plan')})")
    rid = recorder.revision_id
    username = (conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone() or {"username": None})["username"]

    by_task_new, by_task_old = {}, {}
    for b in blocks:
        by_task_new.setdefault(int(b["task_id"]), []).append(b)
    for ev in existing:
        by_task_old.setdefault(ev["planner_task_id"], []).append(ev)

    kept = moved = created = removed = 0
    for tid in sorted(set(by_task_new) | set(by_task_old)):
        new = list(by_task_new.get(tid, []))
        old = list(by_task_old.get(tid, []))
        # 1) exact matches stay untouched
        for b in list(new):
            match = next((o for o in old if o["start_time"] == b["start_utc"] and o["end_time"] == b["end_utc"]), None)
            if match:
                old.remove(match)
                new.remove(b)
                kept += 1
        # 2) reuse remaining old rows by moving them
        for b, o in zip(list(new), list(old)):
            before = recorder.capture("event", o["id"])
            conn.execute(
                """UPDATE events SET start_time = ?, end_time = ?, title = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND user_id = ?""",
                (b["start_utc"], b["end_utc"], _title(b), o["id"], user_id),
            )
            queue_event_sync(conn, user_id, o["id"], "update", rid)
            recorder.updated("event", o["id"], before)
            new.remove(b)
            old.remove(o)
            moved += 1
        # 3) leftovers
        for o in old:
            before = recorder.capture("event", o["id"])
            conn.execute(
                "UPDATE events SET is_deleted = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND user_id = ?",
                (o["id"], user_id),
            )
            queue_event_sync(conn, user_id, o["id"], "delete", rid)
            recorder.deleted("event", o["id"], before)
            removed += 1
        for b in new:
            cur = conn.execute(
                """INSERT INTO events
                       (user_id, username, planner_task_id, title, description, location, category,
                        start_time, end_time, is_all_day, source, transparency)
                   VALUES (?, ?, ?, ?, ?, '', 'Study Block', ?, ?, 0, 'syllabix', 'opaque')""",
                (user_id, username, tid, _title(b),
                 "Scheduled by Syllabix Intelligence", b["start_utc"], b["end_utc"]),
            )
            recorder.created("event", cur.lastrowid)
            created += 1

    summary = (
        f"Rebalanced ({option.get('label', 'plan')}): {created} new, {moved} moved, "
        f"{removed} removed, {kept} kept"
    )
    recorder.finish(summary)
    return {"revision_id": rid, "created": created, "moved": moved, "removed": removed,
            "kept": kept, "summary": summary}


def _title(block):
    suffix = f" ({block['chunk_index']}/{block['chunk_count']})" if block.get("chunk_count", 1) > 1 else ""
    return f"Study: {block['title']}{suffix}"[:255]
