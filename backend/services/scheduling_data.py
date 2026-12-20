"""Load scheduler inputs from the database and manage scheduling preferences."""

import math
import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from db import utc_now_text
from services.mcts_scheduler import CalendarEvent, SchedulerConfig, TaskSpec

# Event sources that are Syllabix/Terra-owned study blocks. Only these are ever
# moved or deleted by the optimizer; every other event is the user's.
STUDY_BLOCK_SOURCES = ("ai", "syllabix")
# Tasks mirrored from external calendars are appointments, not work to schedule.
EXCLUDED_TASK_SUBJECTS = ("Google Calendar",)

DEFAULT_PREFS = {
    "work_start": "09:00",
    "work_end": "21:00",
    "work_days": "0,1,2,3,4,5,6",
    "peak_start": "09:00",
    "peak_end": "12:00",
    "buffer_minutes": 15,
    "block_minutes": 50,
    "max_daily_minutes": 240,
    "horizon_days": 14,
    "semester_start_date": None,
}
MIN_BUFFER_MINUTES = 10
MAX_TASKS = 60


def user_tz(conn, user_id):
    row = conn.execute("SELECT timezone FROM users WHERE id = ?", (user_id,)).fetchone()
    try:
        return ZoneInfo(row["timezone"] if row and row["timezone"] else "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def _hhmm_to_minutes(value):
    h, m = str(value).split(":")
    return int(h) * 60 + int(m)


def get_prefs(conn, user_id):
    row = conn.execute("SELECT * FROM user_schedule_prefs WHERE user_id = ?", (user_id,)).fetchone()
    prefs = dict(DEFAULT_PREFS)
    if row:
        for key in DEFAULT_PREFS:
            if row[key] is not None:
                prefs[key] = row[key]
    return prefs


def validate_prefs(data, current=None):
    """Validate a (partial) prefs payload. Returns (prefs, error)."""
    prefs = dict(current or DEFAULT_PREFS)
    hhmm = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
    for key in ("work_start", "work_end", "peak_start", "peak_end"):
        if key in data and data[key] is not None:
            value = str(data[key]).strip()
            if not hhmm.match(value):
                return None, f"{key} must be HH:MM (24-hour)."
            prefs[key] = value
    if _hhmm_to_minutes(prefs["work_end"]) - _hhmm_to_minutes(prefs["work_start"]) < 30:
        return None, "Working hours must span at least 30 minutes."
    if _hhmm_to_minutes(prefs["peak_end"]) <= _hhmm_to_minutes(prefs["peak_start"]):
        return None, "Peak end must be after peak start."

    if "work_days" in data and data["work_days"] is not None:
        raw = data["work_days"]
        items = raw if isinstance(raw, list) else str(raw).split(",")
        try:
            days = sorted({int(str(x).strip()) for x in items if str(x).strip() != ""})
        except ValueError:
            return None, "work_days must be weekday numbers (Monday = 0)."
        if not days or any(d < 0 or d > 6 for d in days):
            return None, "Pick at least one working day (Monday = 0 … Sunday = 6)."
        prefs["work_days"] = ",".join(str(d) for d in days)

    bounds = {
        "buffer_minutes": (MIN_BUFFER_MINUTES, 120),
        "block_minutes": (15, 180),
        "max_daily_minutes": (30, 960),
        "horizon_days": (1, 60),
    }
    for key, (lo, hi) in bounds.items():
        if key in data and data[key] not in (None, ""):
            try:
                value = int(data[key])
            except (TypeError, ValueError):
                return None, f"{key} must be a whole number."
            if not lo <= value <= hi:
                if key == "buffer_minutes" and value < lo:
                    return None, f"Buffer between blocks must be at least {MIN_BUFFER_MINUTES} minutes."
                return None, f"{key} must be between {lo} and {hi}."
            prefs[key] = value

    if "semester_start_date" in data:
        raw = data["semester_start_date"]
        if raw in (None, ""):
            prefs["semester_start_date"] = None
        else:
            try:
                prefs["semester_start_date"] = date.fromisoformat(str(raw)).isoformat()
            except ValueError:
                return None, "semester_start_date must be YYYY-MM-DD."
    return prefs, None


def save_prefs(conn, user_id, prefs):
    conn.execute(
        """INSERT INTO user_schedule_prefs
               (user_id, work_start, work_end, work_days, peak_start, peak_end,
                buffer_minutes, block_minutes, max_daily_minutes, horizon_days,
                semester_start_date, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (user_id) DO UPDATE SET
               work_start = excluded.work_start,
               work_end = excluded.work_end,
               work_days = excluded.work_days,
               peak_start = excluded.peak_start,
               peak_end = excluded.peak_end,
               buffer_minutes = excluded.buffer_minutes,
               block_minutes = excluded.block_minutes,
               max_daily_minutes = excluded.max_daily_minutes,
               horizon_days = excluded.horizon_days,
               semester_start_date = excluded.semester_start_date,
               updated_at = excluded.updated_at""",
        (
            user_id, prefs["work_start"], prefs["work_end"], prefs["work_days"],
            prefs["peak_start"], prefs["peak_end"], prefs["buffer_minutes"],
            prefs["block_minutes"], prefs["max_daily_minutes"], prefs["horizon_days"],
            prefs["semester_start_date"], utc_now_text(),
        ),
    )


# ---------------------------------------------------------------------------
# Focus velocity calibration
# ---------------------------------------------------------------------------

def focus_velocity(conn, user_id, lookback_days=120):
    """Historical actual/estimated ratio from focus sessions linked to tasks.

    Uses the geometric mean of per-task ratios (robust to outliers), shrunk
    toward 1.0 by sample size (k=3 pseudo-observations) and clamped to
    [0.5, 2.0]. Returns ``{"ratio", "samples", "cv"}``.
    """
    since = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    rows = conn.execute(
        """SELECT t.id, t.estimated_minutes AS est, SUM(f.duration_minutes) AS actual
             FROM planner_tasks t
             JOIN focus_sessions f ON f.task_id = t.id AND f.status = 'completed'
            WHERE t.user_id = ? AND t.completed = 1 AND t.is_deleted = 0
              AND f.user_id = ? AND f.completed_at >= ?
            GROUP BY t.id, t.estimated_minutes""",
        (user_id, user_id, since),
    ).fetchall()
    logs = []
    for row in rows:
        est, actual = row["est"] or 0, row["actual"] or 0
        if est > 0 and actual > 0:
            logs.append(math.log(min(4.0, max(0.25, actual / est))))
    n = len(logs)
    if not n:
        return {"ratio": 1.0, "samples": 0, "cv": 0.25}
    mean = sum(logs) / n
    shrunk = mean * n / (n + 3)
    std = math.sqrt(sum((x - mean) ** 2 for x in logs) / n) if n > 1 else 0.25
    return {
        "ratio": round(min(2.0, max(0.5, math.exp(shrunk))), 3),
        "samples": n,
        "cv": round(min(1.0, max(0.05, std)), 3),
    }


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def parse_event_time(value, is_all_day, tz):
    """Parse stored event times ('YYYY-MM-DD', UTC 'YYYY-MM-DD HH:MM:SS', ISO)."""
    text = str(value or "").strip()
    if not text:
        return None
    if is_all_day or len(text) == 10:
        d = date.fromisoformat(text[:10])
        return datetime.combine(d, time.min, tzinfo=tz)
    parsed = datetime.fromisoformat(text.replace(" ", "T").replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def task_deadline(due_date, due_time, tz):
    if not due_date:
        return None
    try:
        d = date.fromisoformat(str(due_date)[:10])
    except ValueError:
        return None
    try:
        t = datetime.strptime(str(due_time), "%H:%M").time() if due_time else time(23, 59)
    except ValueError:
        t = time(23, 59)
    return datetime.combine(d, t, tzinfo=tz)


def load_inputs(conn, user_id, now=None, overrides=None):
    """Build ``(tasks, events, existing_blocks, cfg, meta)`` for the optimizer."""
    overrides = overrides or {}
    tz = user_tz(conn, user_id)
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    prefs = get_prefs(conn, user_id)
    velocity = focus_velocity(conn, user_id)
    horizon_days = int(overrides.get("horizon_days") or prefs["horizon_days"])

    rows = [dict(r) for r in conn.execute(
        """SELECT id, parent_id, title, subject, due_date, due_time, estimated_minutes,
                  priority, difficulty, origin, completed
             FROM planner_tasks
            WHERE user_id = ? AND is_deleted = 0""",
        (user_id,),
    ).fetchall()]
    by_id = {r["id"]: r for r in rows}
    children = {}
    for r in rows:
        if r["parent_id"] is not None and not r["completed"]:
            children.setdefault(r["parent_id"], []).append(r["id"])

    def excluded(r):
        return r["subject"] in EXCLUDED_TASK_SUBJECTS or r.get("origin") == "google"

    def leaves(tid, seen=None):
        seen = seen or set()
        if tid in seen:
            return []
        seen.add(tid)
        kids = children.get(tid, [])
        if not kids:
            return [tid]
        out = []
        for k in kids:
            out.extend(leaves(k, seen))
        return out

    logged = {
        r["task_id"]: r["minutes"] or 0
        for r in conn.execute(
            """SELECT task_id, SUM(duration_minutes) AS minutes
                 FROM focus_sessions
                WHERE user_id = ? AND status = 'completed' AND task_id IS NOT NULL
                GROUP BY task_id""",
            (user_id,),
        ).fetchall()
    }

    edges = [
        (r["task_id"], r["depends_on_task_id"])
        for r in conn.execute(
            "SELECT task_id, depends_on_task_id FROM task_dependencies WHERE user_id = ?",
            (user_id,),
        ).fetchall()
    ]

    # Inherit deadlines / deps down to leaves.
    def inherited_deadline(tid):
        cur = by_id.get(tid)
        while cur is not None:
            if cur["due_date"]:
                return task_deadline(cur["due_date"], cur["due_time"], tz)
            cur = by_id.get(cur["parent_id"]) if cur["parent_id"] is not None else None
        return None

    def ancestors(tid):
        out, cur = [], by_id.get(tid)
        while cur is not None and cur["parent_id"] is not None:
            out.append(cur["parent_id"])
            cur = by_id.get(cur["parent_id"])
        return out

    leaf_deps = {}
    for task_id, dep_id in edges:
        if task_id not in by_id or dep_id not in by_id:
            continue
        dep_leaves = [x for x in leaves(dep_id) if not by_id[x]["completed"]]
        for leaf in leaves(task_id):
            leaf_deps.setdefault(leaf, set()).update(dep_leaves)

    candidates = []
    for r in rows:
        if r["completed"] or excluded(r) or children.get(r["id"]):
            continue
        deps = set(leaf_deps.get(r["id"], set()))
        for anc in ancestors(r["id"]):
            deps.update(leaf_deps.get(anc, set()))
        deps.discard(r["id"])
        est = max(5, int(r["estimated_minutes"] or 30))
        calibrated = est * velocity["ratio"]
        remaining = max(15, int(round(calibrated - logged.get(r["id"], 0))))
        candidates.append(TaskSpec(
            id=r["id"], title=r["title"], remaining_minutes=remaining,
            deadline=inherited_deadline(r["id"]),
            priority=int(r["priority"] or 2), difficulty=int(r.get("difficulty") or 2),
            depends_on=tuple(sorted(deps)),
        ))

    far = datetime.max.replace(tzinfo=timezone.utc)
    candidates.sort(key=lambda t: (t.deadline or far, t.priority, t.id))
    keep = {t.id for t in candidates[:MAX_TASKS]}
    # Pull in prerequisites of kept tasks so ordering stays enforceable.
    changed = True
    by_spec = {t.id: t for t in candidates}
    while changed:
        changed = False
        for tid in list(keep):
            for dep in by_spec[tid].depends_on:
                if dep in by_spec and dep not in keep:
                    keep.add(dep)
                    changed = True
    tasks = [t for t in candidates if t.id in keep]

    day0 = now.date()
    lo = (day0 - timedelta(days=1)).isoformat()
    hi = (day0 + timedelta(days=horizon_days + 1)).isoformat()
    events, existing = [], []
    now_utc = now.astimezone(timezone.utc)
    for r in conn.execute(
        """SELECT e.id, e.title, e.start_time, e.end_time, e.is_all_day, e.source,
                  e.transparency, e.planner_task_id, COALESCE(c.is_hidden, 0) AS hidden
             FROM events e
             LEFT JOIN user_calendars c ON c.id = e.calendar_id
            WHERE e.user_id = ? AND e.is_deleted = 0
              AND e.end_time >= ? AND e.start_time < ?""",
        (user_id, lo, hi),
    ).fetchall():
        try:
            start = parse_event_time(r["start_time"], r["is_all_day"], tz)
            end = parse_event_time(r["end_time"], r["is_all_day"], tz)
        except ValueError:
            continue
        if start is None or end is None:
            continue
        is_study = r["source"] in STUDY_BLOCK_SOURCES
        events.append(CalendarEvent(
            id=r["id"], start=start, end=end, is_all_day=bool(r["is_all_day"]),
            transparency=r["transparency"] or "opaque", calendar_hidden=bool(r["hidden"]),
            is_study_block=is_study, task_id=r["planner_task_id"], title=r["title"],
        ))
        if is_study and r["planner_task_id"] and start >= now_utc:
            existing.append((r["planner_task_id"], start, end))

    iterations = int(overrides.get("iterations") or 1500)
    budget = int(overrides.get("time_budget_ms") or 400)
    cfg = SchedulerConfig(
        tz=tz,
        now=now,
        horizon_days=horizon_days,
        work_start=_hhmm_to_minutes(prefs["work_start"]),
        work_end=_hhmm_to_minutes(prefs["work_end"]),
        work_days=tuple(int(d) for d in str(prefs["work_days"]).split(",") if d.strip()),
        peak_start=_hhmm_to_minutes(prefs["peak_start"]),
        peak_end=_hhmm_to_minutes(prefs["peak_end"]),
        buffer_minutes=max(MIN_BUFFER_MINUTES, int(prefs["buffer_minutes"])),
        block_minutes=int(prefs["block_minutes"]),
        max_daily_minutes=int(prefs["max_daily_minutes"]),
        iterations=max(50, min(5000, iterations)),
        time_budget_ms=max(100, min(2000, budget)),
        seed=int(overrides.get("seed") if overrides.get("seed") is not None
                 else (user_id * 1_000_003 + day0.toordinal()) % (2 ** 31)),
        velocity_cv=velocity["cv"],
    )
    meta = {"velocity": velocity, "prefs": prefs, "timezone": str(tz)}
    return tasks, events, existing, cfg, meta
