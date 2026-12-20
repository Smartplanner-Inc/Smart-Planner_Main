"""MCTS scheduler: prerequisites, hidden calendars, all-day busy, working hours, buffers."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from services.mcts_scheduler import CalendarEvent, SchedulerConfig, TaskSpec, optimize, split_chunks

TZ = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 21, 7, 0, tzinfo=TZ)          # Monday 07:00 local


def cfg(**kw):
    base = dict(tz=TZ, now=NOW, horizon_days=7, iterations=300, time_budget_ms=2000, seed=11,
                work_start=9 * 60, work_end=18 * 60, peak_start=9 * 60, peak_end=12 * 60,
                buffer_minutes=15, block_minutes=60, max_daily_minutes=300)
    base.update(kw)
    return SchedulerConfig(**base)


def at(day, hour, minute=0):
    d = NOW + timedelta(days=day)
    return d.replace(hour=hour, minute=minute, second=0, microsecond=0)


def blocks_of(option, task_id=None):
    out = []
    for b in option["blocks"]:
        if task_id is None or b["task_id"] == task_id:
            out.append((datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"]), b))
    return out


def all_options(result):
    assert result.options, "scheduler must always return at least one option"
    return result.options


def test_prerequisites_finish_before_dependents_start():
    tasks = [
        # Dependent is MORE urgent than its prerequisite: ordering must still hold.
        TaskSpec(2, "Exam prep", 180, deadline=at(3, 17), priority=1, difficulty=3, depends_on=(1,)),
        TaskSpec(1, "Read chapters", 120, deadline=at(5, 17), priority=3, difficulty=1),
        TaskSpec(3, "Problem set", 120, deadline=at(4, 17), priority=2, depends_on=(1, 2)),
    ]
    result = optimize(tasks, [], cfg())
    for option in all_options(result):
        assert option["components"]["prereq"] == 1.0
        end_1 = max(e for _s, e, _b in blocks_of(option, 1))
        start_2 = min(s for s, _e, _b in blocks_of(option, 2))
        end_2 = max(e for _s, e, _b in blocks_of(option, 2))
        start_3 = min(s for s, _e, _b in blocks_of(option, 3))
        assert end_1 <= start_2
        assert max(end_1, end_2) <= start_3
        assert not option["unscheduled"]


def test_hidden_calendar_events_are_ignored_for_busy_time():
    # A "busy" event covering every working hour of day 1, but on a hidden calendar.
    blocker = dict(start=at(1, 8), end=at(1, 19), transparency="opaque")
    tasks = [TaskSpec(1, "Essay", 240, deadline=at(1, 23), priority=1)]
    only_day1 = cfg(horizon_days=2, work_days=(1,))   # Tuesday only

    hidden = optimize(tasks, [CalendarEvent(1, calendar_hidden=True, **blocker)], only_day1)
    visible = optimize(tasks, [CalendarEvent(1, calendar_hidden=False, **blocker)], only_day1)

    assert sum(b["minutes"] for b in hidden.options[0]["blocks"]) == 240
    assert hidden.options[0]["late_blocks"] == 0
    assert visible.options[0]["blocks"] == []
    assert visible.options[0]["unscheduled"][0]["minutes"] == 240


def test_all_day_busy_event_blocks_whole_day_but_transparent_does_not():
    tasks = [TaskSpec(1, "Project", 600, deadline=at(6, 18), priority=2)]
    busy_all_day = CalendarEvent(1, start=at(1, 0), end=at(2, 0), is_all_day=True, transparency="opaque")
    free_all_day = CalendarEvent(2, start=at(2, 0), end=at(3, 0), is_all_day=True, transparency="transparent")
    result = optimize(tasks, [busy_all_day, free_all_day], cfg(max_daily_minutes=120))
    days_used = {datetime.fromisoformat(b["start"]).date() for b in result.options[0]["blocks"]}
    assert at(1, 0).date() not in days_used          # opaque all-day = unavailable
    metrics = {m["date"]: m for m in result.options[0]["day_metrics"]}
    assert metrics[at(1, 0).date().isoformat()]["capacity_minutes"] == 0
    assert metrics[at(2, 0).date().isoformat()]["capacity_minutes"] > 0  # transparent = free


def test_blocks_respect_working_hours_working_days_and_buffers():
    events = [
        CalendarEvent(1, start=at(0, 10), end=at(0, 11)),
        CalendarEvent(2, start=at(1, 13), end=at(1, 14, 30)),
    ]
    tasks = [TaskSpec(i, f"Task {i}", 150, deadline=at(6, 17), priority=1 + i % 3) for i in range(1, 6)]
    c = cfg(work_days=(0, 1, 2, 3, 4), buffer_minutes=20)
    result = optimize(tasks, events, c)
    for option in all_options(result):
        spans = sorted((s, e) for s, e, _b in blocks_of(option))
        assert spans
        for s, e in spans:
            assert s.weekday() in c.work_days
            assert 9 * 60 <= s.hour * 60 + s.minute and e.hour * 60 + e.minute <= 18 * 60
            assert s.date() == e.date()
            for ev in events:                     # buffer around user events
                assert e + timedelta(minutes=20) <= ev.start or s >= ev.end + timedelta(minutes=20)
        for (s1, e1), (s2, _e2) in zip(spans, spans[1:]):   # buffer between study blocks
            assert s2 >= e1 + timedelta(minutes=20)


def test_buffer_below_minimum_is_rejected():
    with pytest.raises(ValueError):
        optimize([TaskSpec(1, "x", 60)], [], cfg(buffer_minutes=5))


def test_movable_study_blocks_are_not_busy_but_user_events_are():
    study = CalendarEvent(10, start=at(0, 9), end=at(0, 18), is_study_block=True, task_id=1)
    tasks = [TaskSpec(1, "Revise", 60, deadline=at(0, 17), priority=1)]
    result = optimize(tasks, [study], cfg(horizon_days=1))
    assert result.options[0]["blocks"], "own study blocks must not block re-planning"


def test_deadlines_met_when_feasible_and_late_flagged_when_not():
    feasible = optimize([TaskSpec(1, "Lab", 120, deadline=at(1, 12), priority=1)], [], cfg())
    assert feasible.options[0]["late_blocks"] == 0
    assert feasible.options[0]["components"]["deadline"] == 1.0

    impossible = optimize([TaskSpec(1, "Overdue", 60, deadline=at(-1, 12), priority=1)], [], cfg())
    assert impossible.options[0]["late_blocks"] == 1
    assert any("past its deadline" in w for w in impossible.warnings)


def test_hard_tasks_prefer_peak_hours():
    tasks = [TaskSpec(1, "Hard proofs", 120, deadline=at(3, 18), priority=1, difficulty=3)]
    result = optimize(tasks, [], cfg())
    assert all(b["in_peak"] for b in result.options[0]["blocks"])


def test_minimal_churn_keeps_existing_near_blocks():
    tasks = [TaskSpec(1, "Essay", 60, deadline=at(4, 18), priority=2)]
    existing = [(1, at(0, 15), at(0, 16))]   # already planned this afternoon
    result = optimize(tasks, [], cfg(), existing_blocks=existing)
    rec = next(o for o in result.options if o["key"] == "recommended")
    assert rec["moved_near_blocks"] == 0
    assert (rec["blocks"][0]["start"], rec["blocks"][0]["end"]) == (at(0, 15).isoformat(), at(0, 16).isoformat())


def test_alternatives_metrics_and_time_budget():
    tasks = [TaskSpec(i, f"T{i}", 90 + 30 * (i % 4), deadline=at(2 + i % 5, 17),
                      priority=1 + i % 3, difficulty=1 + i % 3, depends_on=((i - 1,) if i % 3 == 0 else ()))
             for i in range(1, 16)]
    c = cfg(iterations=100000, time_budget_ms=250, horizon_days=14)
    result = optimize(tasks, [], c)
    assert result.elapsed_ms < 600                       # wall-clock cap honoured
    assert result.iterations > 0
    assert 0.0 <= result.reward <= 1.0
    assert result.options[0]["key"] == "recommended" == result.best
    labels = {o["label"] for o in result.options} | {
        k for o in result.options for k in o.get("equivalent_to", [])
    }
    assert "Recommended" in labels
    for option in result.options:
        assert len(option["day_metrics"]) == 14
        assert {"scheduled_minutes", "capacity_minutes", "load_ratio", "risk", "risk_level"} <= set(
            option["day_metrics"][0]
        )
        assert set(option["components"]) == {"deadline", "prereq", "peak", "balance", "churn", "earliness"}


def test_deterministic_for_fixed_seed_and_iteration_budget():
    tasks = [TaskSpec(i, f"T{i}", 100, deadline=at(1 + i % 4, 17), priority=1 + i % 3) for i in range(1, 8)]
    c = cfg(iterations=200, time_budget_ms=10_000)
    a, b = optimize(tasks, [], c), optimize(tasks, [], c)
    assert [o["blocks"] for o in a.options] == [o["blocks"] for o in b.options]


def test_split_chunks():
    assert split_chunks(130, 50, 240) == [50, 50, 30]
    assert split_chunks(105, 50, 240) == [50, 55]        # tiny tail merged
    assert split_chunks(5, 50, 240) == [15]


def test_returns_distinct_named_alternatives_with_day_metrics():
    tasks = [
        TaskSpec(1, "Midterm review", 360, deadline=at(6, 17), priority=1, difficulty=3),
        TaskSpec(2, "Essay", 240, deadline=at(6, 17), priority=2),
        TaskSpec(3, "Reading", 180, deadline=at(6, 17), priority=3, difficulty=1),
    ]
    result = optimize(tasks, [], cfg(iterations=600))
    labels = [o["label"] for o in result.options]
    assert labels[0] == "Recommended"
    assert 2 <= len(result.options) <= 3
    assert set(labels[1:]) <= {"Balanced Pacing", "Front-Loaded Before Exams"}
    signatures = {tuple((b["task_id"], b["start"]) for b in o["blocks"]) for o in result.options}
    assert len(signatures) == len(result.options), "alternatives must differ from each other"
    for option in result.options:
        assert 0.0 <= option["reward"] <= 1.0
        assert option["day_metrics"] and {"load_ratio", "risk", "risk_level"} <= set(option["day_metrics"][0])
