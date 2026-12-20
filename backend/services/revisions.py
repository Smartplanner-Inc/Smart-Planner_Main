"""Conflict-safe AI revisions with undo/restore and calendar sync protection.

Every AI change (rebalance apply, syllabus ingest, chat-applied proposals)
records one ``ai_revisions`` row plus one ``ai_revision_items`` row per touched
entity, holding:

* ``before_snapshot`` / ``after_snapshot``: tracked fields at change time,
* ``before_checksum`` / ``after_checksum``: SHA-256 of those fields,
* ``entity_updated_at``: the entity's ``updated_at`` right after the change.

Undo moves an entity from its *after* state back to *before*; restore moves it
from *before* to *after*. Both run a 3-way check first: ``base`` (the state we
expect to be leaving), ``current`` (live row) and ``target``. If ``current`` no
longer matches ``base`` the user edited it manually after the AI run, so the
item is returned as a conflict and nothing is written until the caller picks
``keep_manual`` or ``overwrite`` for it.

Events that are synced to an external calendar are never hard-deleted or
blindly rewritten: the change is queued in ``calendar_sync_queue`` (update or
delete) and the event's ``sync_state`` is set, so the next sync patches or
removes the remote copy instead of leaving orphans or duplicates.
"""

import hashlib
import json

from db import utc_now_text

TASK_FIELDS = (
    "title", "subject", "notes", "due_date", "due_time", "estimated_minutes",
    "priority", "difficulty", "completed", "is_deleted", "parent_id",
)
EVENT_FIELDS = (
    "title", "description", "start_time", "end_time", "is_all_day", "is_deleted",
    "planner_task_id", "source",
)
_TABLES = {"task": ("planner_tasks", TASK_FIELDS), "event": ("events", EVENT_FIELDS)}

KEEP_MANUAL = "keep_manual"
OVERWRITE = "overwrite"


class ConflictError(Exception):
    def __init__(self, conflicts):
        super().__init__(f"{len(conflicts)} conflict(s) need a decision")
        self.conflicts = conflicts


def _norm(value):
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def load_json(value):
    if value is None or isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def dump_json(value):
    return None if value is None else json.dumps(value, sort_keys=True, default=str)


def snapshot(conn, entity_type, entity_id, user_id):
    table, fields = _TABLES[entity_type]
    row = conn.execute(
        f"SELECT {', '.join(fields)}, updated_at FROM {table} WHERE id = ? AND user_id = ?",
        (entity_id, user_id),
    ).fetchone()
    if row is None:
        return None
    snap = {f: _norm(row[f]) for f in fields}
    snap["_updated_at"] = row["updated_at"]
    return snap


def checksum(snap):
    if snap is None:
        return None
    payload = {k: _norm(v) for k, v in snap.items() if not k.startswith("_")}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _matches(current, expected):
    """Does the live row equal an expected snapshot? ``None`` = absent/deleted."""
    if expected is None:
        return current is None or bool(current.get("is_deleted"))
    if current is None:
        return False
    return checksum(current) == checksum(expected)


def _diff(current, expected):
    if current is None or expected is None:
        return []
    return [k for k in current if not k.startswith("_") and _norm(current.get(k)) != _norm(expected.get(k))]


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------

class RevisionRecorder:
    """Collects entity changes made inside one transaction.

    Usage::

        rec = RevisionRecorder(conn, user_id, "rebalance", "Rebalanced 6 blocks")
        before = rec.capture("event", event_id)   # before an update/delete
        ... mutate ...
        rec.updated("event", event_id, before)
        rec.created("task", new_id)
        revision_id = rec.finish()                 # same transaction; caller commits
    """

    def __init__(self, conn, user_id, kind, summary=""):
        self.conn = conn
        self.user_id = user_id
        self.kind = kind
        self.summary = summary
        self.items = []
        cur = conn.execute(
            "INSERT INTO ai_revisions (user_id, kind, summary) VALUES (?, ?, ?)",
            (user_id, kind, summary[:500]),
        )
        self.revision_id = cur.lastrowid

    def capture(self, entity_type, entity_id):
        return snapshot(self.conn, entity_type, entity_id, self.user_id)

    def created(self, entity_type, entity_id):
        self.items.append((entity_type, entity_id, "create", None))

    def updated(self, entity_type, entity_id, before):
        self.items.append((entity_type, entity_id, "update", before))

    def deleted(self, entity_type, entity_id, before):
        self.items.append((entity_type, entity_id, "delete", before))

    def finish(self, summary=None):
        for entity_type, entity_id, action, before in self.items:
            after = snapshot(self.conn, entity_type, entity_id, self.user_id)
            self.conn.execute(
                """INSERT INTO ai_revision_items
                       (revision_id, entity_type, entity_id, action,
                        before_snapshot, after_snapshot, before_checksum, after_checksum,
                        entity_updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    self.revision_id, entity_type, entity_id, action,
                    dump_json(before), dump_json(after), checksum(before), checksum(after),
                    after.get("_updated_at") if after else None,
                ),
            )
        if summary is not None:
            self.conn.execute(
                "UPDATE ai_revisions SET summary = ? WHERE id = ?", (summary[:500], self.revision_id)
            )
        return self.revision_id


# ---------------------------------------------------------------------------
# Calendar sync protection
# ---------------------------------------------------------------------------

def _remote(event_row):
    if event_row.get("google_event_id"):
        return "google", event_row["google_event_id"]
    if event_row.get("sync_provider") and event_row.get("external_event_id"):
        return event_row["sync_provider"], event_row["external_event_id"]
    return None, None


def _event_sync_row(conn, event_id, user_id):
    row = conn.execute(
        """SELECT id, google_event_id, sync_provider, external_event_id, sync_state, is_deleted
             FROM events WHERE id = ? AND user_id = ?""",
        (event_id, user_id),
    ).fetchone()
    return dict(row) if row else None


def queue_event_sync(conn, user_id, event_id, operation, revision_id=None):
    """Queue a remote update/delete for a synced event. No-op for local-only events.

    Returns the operation queued (``'update'``/``'delete'``) or None.
    """
    row = _event_sync_row(conn, event_id, user_id)
    if not row:
        return None
    provider, external_id = _remote(row)
    if not provider:
        return None

    pending = conn.execute(
        """SELECT id, operation FROM calendar_sync_queue
            WHERE user_id = ? AND event_id = ? AND status = 'pending'""",
        (user_id, event_id),
    ).fetchall()

    if operation == "update":
        if any(p["operation"] == "delete" for p in pending):
            # Event is coming back before the remote delete ran: cancel the
            # delete; the remote copy still exists, so just patch it.
            conn.execute(
                """UPDATE calendar_sync_queue SET status = 'cancelled', processed_at = ?
                    WHERE user_id = ? AND event_id = ? AND status = 'pending' AND operation = 'delete'""",
                (utc_now_text(), user_id, event_id),
            )
        if not any(p["operation"] == "update" for p in pending):
            conn.execute(
                """INSERT INTO calendar_sync_queue
                       (user_id, event_id, provider, external_event_id, operation, revision_id)
                   VALUES (?, ?, ?, ?, 'update', ?)""",
                (user_id, event_id, provider, external_id, revision_id),
            )
        conn.execute("UPDATE events SET sync_state = 'pending_update' WHERE id = ?", (event_id,))
        return "update"

    # delete supersedes any pending update
    conn.execute(
        """UPDATE calendar_sync_queue SET status = 'cancelled', processed_at = ?
            WHERE user_id = ? AND event_id = ? AND status = 'pending' AND operation = 'update'""",
        (utc_now_text(), user_id, event_id),
    )
    if not any(p["operation"] == "delete" for p in pending):
        conn.execute(
            """INSERT INTO calendar_sync_queue
                   (user_id, event_id, provider, external_event_id, operation, revision_id)
               VALUES (?, ?, ?, ?, 'delete', ?)""",
            (user_id, event_id, provider, external_id, revision_id),
        )
    conn.execute("UPDATE events SET sync_state = 'pending_delete' WHERE id = ?", (event_id,))
    return "delete"


# ---------------------------------------------------------------------------
# Undo / restore
# ---------------------------------------------------------------------------

def list_revisions(conn, user_id, limit=20):
    revs = [dict(r) for r in conn.execute(
        """SELECT id, kind, summary, status, created_at, reverted_at
             FROM ai_revisions WHERE user_id = ?
            ORDER BY id DESC LIMIT ?""",
        (user_id, limit),
    ).fetchall()]
    for rev in revs:
        counts = conn.execute(
            """SELECT entity_type, action, COUNT(*) AS n FROM ai_revision_items
                WHERE revision_id = ? GROUP BY entity_type, action""",
            (rev["id"],),
        ).fetchall()
        rev["changes"] = [dict(c) for c in counts]
    return revs


def _items(conn, revision_id):
    return [dict(r) for r in conn.execute(
        "SELECT * FROM ai_revision_items WHERE revision_id = ? ORDER BY id", (revision_id,)
    ).fetchall()]


def _label(snap):
    if not snap:
        return ""
    return snap.get("title") or ""


def plan_revert(conn, user_id, revision_id, direction="undo"):
    """Compute the 3-way plan for undo (after -> before) or restore (before -> after).

    Returns ``(revision, steps, conflicts)``; ``steps`` are items to change,
    ``conflicts`` need a user decision. Raises LookupError if not found.
    """
    rev = conn.execute(
        "SELECT * FROM ai_revisions WHERE id = ? AND user_id = ?", (revision_id, user_id)
    ).fetchone()
    if rev is None:
        raise LookupError("Revision not found")
    rev = dict(rev)

    wanted_state = "applied" if direction == "undo" else "reverted"
    steps, conflicts = [], []
    for item in _items(conn, revision_id):
        if item["state"] != wanted_state:
            continue
        before = load_json(item["before_snapshot"])
        after = load_json(item["after_snapshot"])
        if item["action"] == "create":
            before = None
        base, target = (after, before) if direction == "undo" else (before, after)
        current = snapshot(conn, item["entity_type"], item["entity_id"], user_id)
        entry = {
            "item_id": item["id"],
            "entity_type": item["entity_type"],
            "entity_id": item["entity_id"],
            "action": item["action"],
            "title": _label(current) or _label(after) or _label(before),
            "target": target,
            "current": current,
        }
        if _matches(current, target):
            entry["noop"] = True
            steps.append(entry)
        elif _matches(current, base):
            steps.append(entry)
        else:
            entry["changed_fields"] = _diff(current, base) if base else ["deleted" if current is None else "is_deleted"]
            entry["ai_updated_at"] = item["entity_updated_at"]
            entry["current_updated_at"] = current.get("_updated_at") if current else None
            entry["edited_after_ai"] = bool(
                current and item["entity_updated_at"]
                and str(current.get("_updated_at") or "") > str(item["entity_updated_at"])
            )
            conflicts.append(entry)
    return rev, steps, conflicts


def public_conflict(c):
    def strip(s):
        return None if s is None else {k: v for k, v in s.items() if not k.startswith("_")}

    return {
        "item_id": c["item_id"],
        "entity_type": c["entity_type"],
        "entity_id": c["entity_id"],
        "title": c["title"],
        "changed_fields": c.get("changed_fields", []),
        "edited_after_ai": c.get("edited_after_ai", False),
        "current": strip(c["current"]),
        "target": strip(c["target"]),
        "options": [KEEP_MANUAL, OVERWRITE],
    }


def _write_target(conn, user_id, entity_type, entity_id, target, revision_id):
    table, fields = _TABLES[entity_type]
    current = snapshot(conn, entity_type, entity_id, user_id)
    if current is None:
        return  # row was hard-deleted; nothing safe to restore onto

    if target is None:
        # Undo of a create: soft-delete (never hard-delete user-visible rows).
        conn.execute(
            f"UPDATE {table} SET is_deleted = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND user_id = ?",
            (entity_id, user_id),
        )
        if entity_type == "event":
            queue_event_sync(conn, user_id, entity_id, "delete", revision_id)
        return

    values = [target.get(f) for f in fields]
    assignments = ", ".join(f"{f} = ?" for f in fields)
    conn.execute(
        f"UPDATE {table} SET {assignments}, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND user_id = ?",
        (*values, entity_id, user_id),
    )
    if entity_type == "event":
        if target.get("is_deleted"):
            queue_event_sync(conn, user_id, entity_id, "delete", revision_id)
        else:
            queue_event_sync(conn, user_id, entity_id, "update", revision_id)


def revert(conn, user_id, revision_id, direction="undo", resolutions=None):
    """Undo or restore a revision atomically.

    ``resolutions`` maps ``item_id`` (int or str) to ``keep_manual`` or
    ``overwrite``. Raises :class:`ConflictError` (nothing written) if any
    conflict lacks a resolution. Caller commits.
    """
    resolutions = {int(k): v for k, v in (resolutions or {}).items()}
    rev, steps, conflicts = plan_revert(conn, user_id, revision_id, direction)

    unresolved = [c for c in conflicts if resolutions.get(c["item_id"]) not in (KEEP_MANUAL, OVERWRITE)]
    if unresolved:
        raise ConflictError([public_conflict(c) for c in unresolved])

    done_state = "reverted" if direction == "undo" else "applied"
    changed = kept = 0
    for step in steps:
        if not step.get("noop"):
            _write_target(conn, user_id, step["entity_type"], step["entity_id"], step["target"], revision_id)
            changed += 1
        conn.execute("UPDATE ai_revision_items SET state = ? WHERE id = ?", (done_state, step["item_id"]))
    for c in conflicts:
        if resolutions[c["item_id"]] == OVERWRITE:
            _write_target(conn, user_id, c["entity_type"], c["entity_id"], c["target"], revision_id)
            conn.execute("UPDATE ai_revision_items SET state = ? WHERE id = ?", (done_state, c["item_id"]))
            changed += 1
        else:
            conn.execute("UPDATE ai_revision_items SET state = 'kept_manual' WHERE id = ?", (c["item_id"],))
            kept += 1

    if direction == "undo":
        status = "partially_undone" if kept else "undone"
        conn.execute(
            "UPDATE ai_revisions SET status = ?, reverted_at = ? WHERE id = ?",
            (status, utc_now_text(), revision_id),
        )
    else:
        conn.execute(
            "UPDATE ai_revisions SET status = 'applied', reverted_at = NULL WHERE id = ?", (revision_id,)
        )
    pending_sync = conn.execute(
        "SELECT COUNT(*) AS n FROM calendar_sync_queue WHERE revision_id = ? AND status = 'pending'",
        (revision_id,),
    ).fetchone()["n"]
    return {"revision_id": revision_id, "direction": direction, "changed": changed,
            "kept_manual": kept, "pending_calendar_sync": pending_sync}
