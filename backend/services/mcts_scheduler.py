"""Monte Carlo Tree Search study-block scheduler (``rebalance``).

Pure Python, no Flask/DB imports: everything arrives as plain dataclasses so
the engine is deterministic for a given seed and fully unit-testable.

Model
-----
* Time is wall-clock minutes in the user's timezone: ``abs = day * 1440 +
  minute_of_day`` with day 0 = today.
* **Free time** per day = working window (on working days) minus busy
  intervals, each busy interval widened by the buffer so study blocks never sit
  back-to-back with anything. Busy intervals come from calendar events that are
  (a) not on a hidden calendar, (b) opaque (``transparency != 'transparent'``)
  and (c) not movable Syllabix study blocks. Opaque **all-day** events block
  the whole day.
* Each task's remaining work (already scaled by the user's focus velocity) is
  split into chunks of ``block_minutes``.
* **MCTS**: state = remaining chunks + free intervals + per-day load. An action
  places the next chunk of an *available* task (all prerequisites fully
  placed) using a placement strategy: ``earliest``, ``peak`` (earliest start in
  peak hours before the deadline) or ``balanced`` (least-loaded day before the
  deadline). Selection uses UCT; rollouts use an EDF-biased default policy; the
  best complete schedule seen in any rollout is kept.
* **Reward** in [0, 1] = weighted mean of deadline, prerequisite, peak-energy,
  load-balance, churn and earliness scores. Different weight profiles yield the
  alternative trade-offs returned next to the recommended plan.
"""

import math
import random
import time as _time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple

DAY = 1440
MIN_CHUNK = 15
STRATEGIES = ("earliest", "peak", "balanced")

PROFILES = {
    "recommended": {
        "label": "Recommended",
        "description": "Best overall balance of deadlines, energy and stability.",
        "weights": {"deadline": 0.40, "prereq": 0.15, "peak": 0.10, "balance": 0.12,
                    "churn": 0.13, "earliness": 0.10},
        "strategy_bias": {"earliest": 0.4, "peak": 0.3, "balanced": 0.3},
    },
    "balanced_pacing": {
        "label": "Balanced Pacing",
        "description": "Spreads work evenly across days to prevent cramming.",
        "weights": {"deadline": 0.40, "prereq": 0.15, "peak": 0.08, "balance": 0.27,
                    "churn": 0.05, "earliness": 0.05},
        "strategy_bias": {"earliest": 0.15, "peak": 0.15, "balanced": 0.7},
    },
    "front_loaded": {
        "label": "Front-Loaded Before Exams",
        "description": "Finishes work as early as possible to leave slack before deadlines.",
        "weights": {"deadline": 0.40, "prereq": 0.15, "peak": 0.08, "balance": 0.04,
                    "churn": 0.03, "earliness": 0.30},
        "strategy_bias": {"earliest": 0.7, "peak": 0.2, "balanced": 0.1},
    },
}


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TaskSpec:
    id: int
    title: str
    remaining_minutes: int
    deadline: Optional[datetime] = None      # timezone-aware; None = no deadline
    priority: int = 2                        # 1 high .. 3 low
    difficulty: int = 2                      # 1 easy .. 3 hard
    depends_on: Tuple[int, ...] = ()


@dataclass(frozen=True)
class CalendarEvent:
    id: Optional[int]
    start: datetime                          # aware; for all-day: local midnight of first day
    end: datetime                            # aware; for all-day: local midnight after last day
    is_all_day: bool = False
    transparency: str = "opaque"             # 'opaque' (busy) | 'transparent' (free)
    calendar_hidden: bool = False
    is_study_block: bool = False             # movable Syllabix/Terra block
    task_id: Optional[int] = None
    title: str = ""


@dataclass(frozen=True)
class SchedulerConfig:
    tz: object                               # tzinfo
    now: datetime                            # aware
    horizon_days: int = 14
    work_start: int = 9 * 60                 # minutes from local midnight
    work_end: int = 21 * 60
    work_days: Tuple[int, ...] = (0, 1, 2, 3, 4, 5, 6)   # Monday = 0
    peak_start: int = 9 * 60
    peak_end: int = 12 * 60
    buffer_minutes: int = 15
    block_minutes: int = 50
    max_daily_minutes: int = 240
    slot_minutes: int = 15
    lead_minutes: int = 15                   # don't start a block in the next N minutes
    iterations: int = 1500                   # total across profiles
    time_budget_ms: int = 400                # wall-clock cap across profiles
    seed: int = 0
    churn_horizon_hours: int = 48
    exploration: float = 1.41
    max_branching_tasks: int = 4
    profiles: Tuple[str, ...] = ("recommended", "balanced_pacing", "front_loaded")
    velocity_cv: float = 0.25                # uncertainty of duration estimates


# ---------------------------------------------------------------------------
# Busy-time computation (calendar awareness)
# ---------------------------------------------------------------------------

def _to_abs(dt, cfg, day0):
    local = dt.astimezone(cfg.tz)
    days = (local.date() - day0).days
    return days * DAY + local.hour * 60 + local.minute


def busy_intervals(events: Sequence[CalendarEvent], cfg: SchedulerConfig, day0: date):
    """Filter events to the ones that make the user unavailable.

    Returns ``(intervals, fixed_study_blocks)`` as abs-minute pairs. Hidden
    calendars and transparent events are ignored; movable study blocks are not
    busy (they are being re-planned) unless they already started.
    """
    out = []
    now_abs = _to_abs(cfg.now, cfg, day0)
    for ev in events:
        if ev.calendar_hidden:
            continue
        if (ev.transparency or "opaque").lower() == "transparent":
            continue
        if ev.is_all_day:
            first = ev.start.astimezone(cfg.tz).date() if isinstance(ev.start, datetime) else ev.start
            last = ev.end.astimezone(cfg.tz).date() if isinstance(ev.end, datetime) else ev.end
            if last <= first:
                last = first + timedelta(days=1)
            out.append(((first - day0).days * DAY, (last - day0).days * DAY))
            continue
        start, end = _to_abs(ev.start, cfg, day0), _to_abs(ev.end, cfg, day0)
        if end <= start:
            continue
        if ev.is_study_block and start >= now_abs:
            continue  # movable: the optimizer owns this time
        out.append((start, end))
    return out


def _subtract(window, busy):
    a, b = window
    pieces = [(a, b)]
    for s, e in busy:
        nxt = []
        for x, y in pieces:
            if e <= x or s >= y:
                nxt.append((x, y))
                continue
            if s > x:
                nxt.append((x, s))
            if e < y:
                nxt.append((e, y))
        pieces = nxt
    return [(x, y) for x, y in pieces if y - x >= MIN_CHUNK]


def _ceil_to(value, step):
    return -(-value // step) * step


def free_intervals(cfg: SchedulerConfig, events: Sequence[CalendarEvent], day0: date):
    """Free (abs start, abs end) intervals per day, after busy time + buffers."""
    busy = busy_intervals(events, cfg, day0)
    buf = cfg.buffer_minutes
    widened = sorted((s - buf, e + buf) for s, e in busy)
    now_abs = _to_abs(cfg.now, cfg, day0)
    earliest = _ceil_to(now_abs + cfg.lead_minutes, cfg.slot_minutes)
    days = []
    for d in range(cfg.horizon_days):
        weekday = (day0 + timedelta(days=d)).weekday()
        if weekday not in cfg.work_days or cfg.work_end <= cfg.work_start:
            days.append([])
            continue
        start = max(d * DAY + cfg.work_start, earliest)
        end = d * DAY + cfg.work_end
        if end - start < MIN_CHUNK:
            days.append([])
            continue
        relevant = [(s, e) for s, e in widened if e > start and s < end]
        days.append(_subtract((start, end), relevant))
    return days


# ---------------------------------------------------------------------------
# Search state
# ---------------------------------------------------------------------------

@dataclass
class _Task:
    id: int
    title: str
    chunks: List[int]
    deadline: Optional[int]                  # abs minutes (may be negative / > horizon)
    priority: int
    difficulty: int
    deps: Tuple[int, ...]
    hardness: float


class _State:
    __slots__ = ("free", "load", "progress", "last_end", "placements", "dead")

    def __init__(self, free, load, progress, last_end, placements, dead):
        self.free = free              # list[list[(a, b)]] per day
        self.load = load              # list[int] minutes scheduled per day
        self.progress = progress      # task_id -> chunks placed
        self.last_end = last_end      # task_id -> abs end of last placed chunk
        self.placements = placements  # list[(task_id, chunk_idx, start, end)]
        self.dead = dead              # set of task ids that could not be (fully) placed

    def copy(self):
        return _State([list(d) for d in self.free], list(self.load), dict(self.progress),
                      dict(self.last_end), list(self.placements), set(self.dead))


class _Problem:
    def __init__(self, tasks: Dict[int, _Task], cfg: SchedulerConfig, free, now_abs):
        self.tasks = tasks
        self.cfg = cfg
        self.initial_free = free
        self.now_abs = now_abs
        self.horizon_end = cfg.horizon_days * DAY
        self.total_minutes = sum(sum(t.chunks) for t in tasks.values())
        self.dependents = {tid: [] for tid in tasks}
        for t in tasks.values():
            for dep in t.deps:
                if dep in self.dependents:
                    self.dependents[dep].append(t.id)

    def initial_state(self):
        return _State([list(d) for d in self.initial_free], [0] * self.cfg.horizon_days,
                      {tid: 0 for tid in self.tasks}, {}, [], set())

    def _done(self, state, tid):
        return state.progress[tid] >= len(self.tasks[tid].chunks)

    def available(self, state):
        avail = []
        for tid, task in self.tasks.items():
            if tid in state.dead or self._done(state, tid):
                continue
            if all(self._done(state, d) for d in task.deps if d in self.tasks):
                avail.append(tid)
        return avail

    def urgency_key(self, tid):
        t = self.tasks[tid]
        return (t.deadline if t.deadline is not None else 10 ** 9, t.priority, -t.hardness, tid)

    def actions(self, state):
        avail = sorted(self.available(state), key=self.urgency_key)[: self.cfg.max_branching_tasks]
        return [(tid, s) for tid in avail for s in STRATEGIES]

    def ready_time(self, state, tid):
        t = self.tasks[tid]
        ready = self.now_abs
        for dep in t.deps:
            if dep in state.last_end:
                ready = max(ready, state.last_end[dep])
        if tid in state.last_end:
            ready = max(ready, state.last_end[tid])
        return ready

    def _fit_in_day(self, state, day, length, ready, peak=False):
        cfg = self.cfg
        if state.load[day] + length > cfg.max_daily_minutes:
            return None
        for idx, (a, b) in enumerate(state.free[day]):
            s = _ceil_to(max(a, ready), cfg.slot_minutes)
            if peak:
                s = max(s, _ceil_to(day * DAY + cfg.peak_start, cfg.slot_minutes))
                if s >= day * DAY + cfg.peak_end:
                    continue
            if s + length <= b:
                return idx, s
        return None

    def place(self, state, tid, strategy):
        """Place the next chunk of ``tid``. Returns False (and marks dead) if impossible."""
        t = self.tasks[tid]
        length = t.chunks[state.progress[tid]]
        ready = self.ready_time(state, tid)
        first_day = max(0, ready // DAY)
        n_days = self.cfg.horizon_days
        if first_day >= n_days:
            state.dead.add(tid)
            return False
        deadline_day = n_days - 1
        if t.deadline is not None:
            deadline_day = min(n_days - 1, (t.deadline - 1) // DAY)

        choice = None
        if strategy == "peak" and deadline_day >= first_day:
            for day in range(first_day, deadline_day + 1):
                fit = self._fit_in_day(state, day, length, ready, peak=True)
                if fit and (t.deadline is None or fit[1] + length <= t.deadline):
                    choice = (day, fit)
                    break
        elif strategy == "balanced" and deadline_day >= first_day:
            best = None
            for day in range(first_day, deadline_day + 1):
                fit = self._fit_in_day(state, day, length, ready)
                if fit and (t.deadline is None or fit[1] + length <= t.deadline):
                    key = (state.load[day], day)
                    if best is None or key < best[0]:
                        best = (key, day, fit)
            if best:
                choice = (best[1], best[2])
        if choice is None:  # 'earliest' or fallback (may land after the deadline)
            for day in range(first_day, n_days):
                fit = self._fit_in_day(state, day, length, ready)
                if fit:
                    choice = (day, fit)
                    break
        if choice is None:
            state.dead.add(tid)
            return False

        day, (idx, start) = choice
        end = start + length
        a, b = state.free[day][idx]
        buf = self.cfg.buffer_minutes
        replacement = []
        if start - buf - a >= MIN_CHUNK:
            replacement.append((a, start - buf))
        if b - (end + buf) >= MIN_CHUNK:
            replacement.append((end + buf, b))
        state.free[day][idx:idx + 1] = replacement
        state.load[day] += length
        state.placements.append((tid, state.progress[tid], start, end))
        state.progress[tid] += 1
        state.last_end[tid] = end
        return True

    def apply(self, state, action):
        tid, strategy = action
        self.place(state, tid, strategy)

    def terminal(self, state):
        return not self.available(state)


# ---------------------------------------------------------------------------
# Reward
# ---------------------------------------------------------------------------

def _overlap(a, b, x, y):
    return max(0, min(b, y) - max(a, x))


def evaluate(problem: _Problem, state: _State, weights, existing_blocks=()):
    """Score a complete state. Returns (reward, components)."""
    cfg = problem.cfg
    tasks = problem.tasks
    total = max(1, problem.total_minutes)

    placed_minutes = {tid: 0 for tid in tasks}
    late_minutes = 0
    for tid, _idx, s, e in state.placements:
        placed_minutes[tid] += e - s
        dl = tasks[tid].deadline
        if dl is not None and e > dl:
            late_minutes += e - s
    unscheduled = sum(sum(t.chunks) - placed_minutes[tid] for tid, t in tasks.items())
    miss_ratio = min(1.0, (late_minutes + unscheduled) / total)
    deadline_score = (1.0 - miss_ratio) ** 3

    # Prerequisite ordering: every chunk of a dependent starts after all
    # prerequisite chunks end (and prerequisites must be complete).
    first_start, last_end = {}, {}
    for tid, _idx, s, e in state.placements:
        first_start[tid] = min(first_start.get(tid, s), s)
        last_end[tid] = max(last_end.get(tid, e), e)
    edges = violations = 0
    for tid, t in tasks.items():
        if tid not in first_start:
            continue
        for dep in t.deps:
            if dep not in tasks:
                continue
            edges += 1
            complete = placed_minutes[dep] >= sum(tasks[dep].chunks)
            if not complete or last_end.get(dep, 10 ** 9) > first_start[tid]:
                violations += 1
    prereq_score = 1.0 - (violations / edges if edges else 0.0)

    # Energy: hard / high-priority chunks inside peak hours.
    num = den = 0.0
    for tid, _idx, s, e in state.placements:
        day = s // DAY
        w = tasks[tid].hardness ** 2
        frac = _overlap(s, e, day * DAY + cfg.peak_start, day * DAY + cfg.peak_end) / max(1, e - s)
        num += w * frac
        den += w
    peak_score = num / den if den else 1.0

    # Load balance across working days up to the last scheduled day.
    if state.placements:
        last_day = max(e for *_x, e in state.placements) // DAY
        loads = [state.load[d] for d in range(0, min(cfg.horizon_days, last_day + 1))
                 if problem.initial_free[d]]
        if len(loads) > 1:
            mean = sum(loads) / len(loads)
            std = math.sqrt(sum((x - mean) ** 2 for x in loads) / len(loads))
            balance_score = 1.0 / (1.0 + (std / mean if mean else 0.0))
        else:
            balance_score = 1.0
    else:
        balance_score = 1.0

    # Churn: keep blocks the user already has close to now.
    horizon = problem.now_abs + cfg.churn_horizon_hours * 60
    near = [b for b in existing_blocks if problem.now_abs <= b[1] < horizon]
    if near:
        kept_set = {(tid, s, e) for tid, _i, s, e in state.placements}
        moved = sum(1 for tid, s, e in near if (tid, s, e) not in kept_set)
        churn_score = 1.0 - moved / len(near)
    else:
        churn_score = 1.0

    # Earliness: share of the (now -> deadline) window left as slack.
    fractions = []
    for tid, t in tasks.items():
        if tid not in last_end or placed_minutes[tid] < sum(t.chunks):
            fractions.append(0.0)
            continue
        dl = t.deadline if t.deadline is not None else problem.horizon_end
        window = dl - problem.now_abs
        if window <= 0:
            fractions.append(0.0)
            continue
        fractions.append(max(0.0, min(1.0, (dl - last_end[tid]) / window)))
    earliness_score = sum(fractions) / len(fractions) if fractions else 1.0

    components = {
        "deadline": deadline_score,
        "prereq": prereq_score,
        "peak": peak_score,
        "balance": balance_score,
        "churn": churn_score,
        "earliness": earliness_score,
    }
    wsum = sum(weights.values())
    reward = sum(weights[k] * components[k] for k in weights) / wsum
    return reward, components


# ---------------------------------------------------------------------------
# MCTS
# ---------------------------------------------------------------------------

class _Node:
    __slots__ = ("state", "parent", "action", "children", "untried", "visits", "value", "terminal")

    def __init__(self, state, parent, action, untried, terminal):
        self.state = state
        self.parent = parent
        self.action = action
        self.children = []
        self.untried = untried
        self.visits = 0
        self.value = 0.0
        self.terminal = terminal


def _rollout_policy(problem, state, rng, bias):
    avail = problem.available(state)
    if not avail:
        return None
    if rng.random() < 0.75:
        tid = min(avail, key=problem.urgency_key)
    else:
        tid = rng.choice(avail)
    r, acc = rng.random(), 0.0
    strategy = STRATEGIES[0]
    for s in STRATEGIES:
        acc += bias[s]
        if r <= acc:
            strategy = s
            break
    return tid, strategy


def _greedy(problem, strategy):
    state = problem.initial_state()
    while True:
        avail = problem.available(state)
        if not avail:
            return state
        problem.place(state, min(avail, key=problem.urgency_key), strategy)


def _search(problem, profile, existing_blocks, iterations, deadline_at, rng):
    weights = PROFILES[profile]["weights"]
    bias = PROFILES[profile]["strategy_bias"]

    best_state, best_reward, best_components = None, -1.0, None

    def consider(state):
        nonlocal best_state, best_reward, best_components
        reward, comps = evaluate(problem, state, weights, existing_blocks)
        if reward > best_reward + 1e-12:
            best_state, best_reward, best_components = state, reward, comps
        return reward

    # Deterministic greedy seeds guarantee a sane floor.
    for strategy in STRATEGIES:
        consider(_greedy(problem, strategy))
    seeded = _keep_existing(problem, existing_blocks)
    if seeded is not None:
        consider(seeded)

    root_state = problem.initial_state()
    root = _Node(root_state, None, None, problem.actions(root_state), problem.terminal(root_state))
    done = 0
    while done < iterations and _time.perf_counter() < deadline_at:
        node = root
        # Selection (UCT)
        while not node.terminal and not node.untried and node.children:
            log_n = math.log(node.visits)
            c = problem.cfg.exploration
            node = max(
                node.children,
                key=lambda ch: ch.value / ch.visits + c * math.sqrt(log_n / ch.visits),
            )
        # Expansion
        if not node.terminal and node.untried:
            action = node.untried.pop(rng.randrange(len(node.untried)))
            child_state = node.state.copy()
            problem.apply(child_state, action)
            child = _Node(child_state, node, action, problem.actions(child_state),
                          problem.terminal(child_state))
            node.children.append(child)
            node = child
        # Simulation
        sim = node.state.copy()
        while True:
            act = _rollout_policy(problem, sim, rng, bias)
            if act is None:
                break
            problem.apply(sim, act)
        reward = consider(sim)
        # Backpropagation
        while node is not None:
            node.visits += 1
            node.value += reward
            node = node.parent
        done += 1
    return best_state, best_reward, best_components, done


def _keep_existing(problem, existing_blocks):
    """Seed: keep existing future blocks in place, then fill greedily."""
    if not existing_blocks:
        return None
    state = problem.initial_state()
    by_task = {}
    for tid, s, e in sorted(existing_blocks, key=lambda b: b[1]):
        by_task.setdefault(tid, []).append((s, e))
    for tid in _topological(problem):
        task = problem.tasks[tid]
        # Only keep a dependent's blocks once its prerequisites are complete.
        if any(not problem._done(state, d) for d in task.deps):
            continue
        for s, e in by_task.get(tid, ()):
            idx = state.progress[tid]
            if idx >= len(task.chunks) or s < problem.ready_time(state, tid):
                break
            day = s // DAY
            if day < 0 or day >= problem.cfg.horizon_days:
                break
            slot = next((i for i, (a, b) in enumerate(state.free[day]) if a <= s and e <= b), None)
            if slot is None or e - s != task.chunks[idx]:
                break
            if state.load[day] + (e - s) > problem.cfg.max_daily_minutes:
                break
            a, b = state.free[day][slot]
            buf = problem.cfg.buffer_minutes
            rep = []
            if s - buf - a >= MIN_CHUNK:
                rep.append((a, s - buf))
            if b - (e + buf) >= MIN_CHUNK:
                rep.append((e + buf, b))
            state.free[day][slot:slot + 1] = rep
            state.load[day] += e - s
            state.placements.append((tid, idx, s, e))
            state.progress[tid] += 1
            state.last_end[tid] = e
    while True:
        avail = problem.available(state)
        if not avail:
            return state
        problem.place(state, min(avail, key=problem.urgency_key), "earliest")


def _topological(problem):
    order, seen = [], set()

    def visit(tid):
        if tid in seen:
            return
        seen.add(tid)
        for dep in problem.tasks[tid].deps:
            visit(dep)
        order.append(tid)

    for tid in sorted(problem.tasks, key=problem.urgency_key):
        visit(tid)
    return order


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def split_chunks(minutes, block_minutes, max_daily):
    block = max(MIN_CHUNK, min(block_minutes, max_daily))
    minutes = max(MIN_CHUNK, int(_ceil_to(int(minutes), 5)))
    chunks = []
    while minutes > 0:
        size = min(block, minutes)
        chunks.append(size)
        minutes -= size
    if len(chunks) > 1 and chunks[-1] < MIN_CHUNK:
        tail = chunks.pop()
        chunks[-1] += tail
    return chunks


@dataclass
class ScheduleResult:
    options: List[dict]
    best: str
    iterations: int
    elapsed_ms: int
    reward: float
    warnings: List[str] = field(default_factory=list)

    def to_dict(self):
        return {
            "options": self.options,
            "best": self.best,
            "iterations": self.iterations,
            "elapsed_ms": self.elapsed_ms,
            "reward": round(self.reward, 4),
            "warnings": self.warnings,
        }


def optimize(tasks: Sequence[TaskSpec], events: Sequence[CalendarEvent], cfg: SchedulerConfig,
             existing_blocks: Sequence[Tuple[int, datetime, datetime]] = ()):
    """Run MCTS for every configured profile and return a :class:`ScheduleResult`.

    ``existing_blocks`` are the user's current future study blocks as
    ``(task_id, start, end)``; they drive the churn penalty.
    """
    started = _time.perf_counter()
    if cfg.buffer_minutes < 10:
        raise ValueError("buffer_minutes must be at least 10")
    day0 = cfg.now.astimezone(cfg.tz).date()
    now_abs = _to_abs(cfg.now, cfg, day0)
    free = free_intervals(cfg, events, day0)

    warnings = []
    internal = {}
    known = {t.id for t in tasks}
    for t in tasks:
        if t.remaining_minutes <= 0:
            continue
        deadline = _to_abs(t.deadline, cfg, day0) if t.deadline else None
        hardness = ((4 - max(1, min(3, t.priority))) + max(1, min(3, t.difficulty))) / 6.0
        internal[t.id] = _Task(
            id=t.id, title=t.title,
            chunks=split_chunks(t.remaining_minutes, cfg.block_minutes, cfg.max_daily_minutes),
            deadline=deadline, priority=t.priority, difficulty=t.difficulty,
            deps=tuple(d for d in t.depends_on if d in known), hardness=hardness,
        )
        if deadline is not None and deadline <= now_abs:
            warnings.append(f"'{t.title}' is already past its deadline.")
    # Prerequisites that need no more work are satisfied; drop them as deps.
    for t in internal.values():
        t.deps = tuple(d for d in t.deps if d in internal)

    problem = _Problem(internal, cfg, free, now_abs)
    existing_abs = [
        (tid, _to_abs(s, cfg, day0), _to_abs(e, cfg, day0))
        for tid, s, e in existing_blocks if tid in internal
    ]

    profiles = [p for p in cfg.profiles if p in PROFILES] or ["recommended"]
    rng = random.Random(cfg.seed)
    total_iterations = 0
    options = []
    budget_s = cfg.time_budget_ms / 1000.0
    for i, profile in enumerate(profiles):
        remaining_profiles = len(profiles) - i
        elapsed = _time.perf_counter() - started
        slice_end = _time.perf_counter() + max(0.0, (budget_s - elapsed) / remaining_profiles)
        iters = max(1, (cfg.iterations - total_iterations) // remaining_profiles)
        state, reward, comps, done = _search(problem, profile, existing_abs, iters, slice_end, rng)
        total_iterations += done
        options.append(_describe(problem, state, reward, comps, profile, day0, existing_abs))

    options = _dedupe(options)
    best = options[0]["key"]
    elapsed_ms = int((_time.perf_counter() - started) * 1000)
    unscheduled = options[0]["unscheduled"]
    if unscheduled:
        warnings.append(
            f"{len(unscheduled)} task(s) could not be fully scheduled in the "
            f"{cfg.horizon_days}-day window."
        )
    return ScheduleResult(options=options, best=best, iterations=total_iterations,
                          elapsed_ms=elapsed_ms, reward=options[0]["reward"], warnings=warnings)


def _dedupe(options):
    """Drop alternatives identical to an earlier option, noting them on the kept one."""
    by_signature, out = {}, []
    for opt in options:
        signature = tuple((b["task_id"], b["start"]) for b in opt["blocks"])
        if signature in by_signature:
            by_signature[signature].setdefault("equivalent_to", []).append(opt["label"])
            continue
        by_signature[signature] = opt
        out.append(opt)
    return out


def _abs_to_dt(abs_min, cfg, day0):
    day, minute = divmod(abs_min, DAY)
    d = day0 + timedelta(days=day)
    naive = datetime(d.year, d.month, d.day) + timedelta(minutes=minute)
    return naive.replace(tzinfo=cfg.tz)


def _describe(problem, state, reward, comps, profile, day0, existing_abs):
    cfg = problem.cfg
    tasks = problem.tasks
    blocks = []
    counts = {tid: len(t.chunks) for tid, t in tasks.items()}
    for tid, idx, s, e in sorted(state.placements, key=lambda p: p[2]):
        start_dt, end_dt = _abs_to_dt(s, cfg, day0), _abs_to_dt(e, cfg, day0)
        dl = tasks[tid].deadline
        blocks.append({
            "task_id": tid,
            "title": tasks[tid].title,
            "chunk_index": idx + 1,
            "chunk_count": counts[tid],
            "start": start_dt.isoformat(),
            "end": end_dt.isoformat(),
            "start_utc": start_dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            "end_utc": end_dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            "date": start_dt.date().isoformat(),
            "start_time": start_dt.strftime("%H:%M"),
            "end_time": end_dt.strftime("%H:%M"),
            "minutes": e - s,
            "late": dl is not None and e > dl,
            "in_peak": _overlap(s, e, (s // DAY) * DAY + cfg.peak_start,
                                (s // DAY) * DAY + cfg.peak_end) > 0,
        })

    placed = {tid: 0 for tid in tasks}
    finish = {}
    for tid, _i, s, e in state.placements:
        placed[tid] += e - s
        finish[tid] = max(finish.get(tid, e), e)
    unscheduled = [
        {"task_id": tid, "title": t.title, "minutes": sum(t.chunks) - placed[tid]}
        for tid, t in tasks.items() if placed[tid] < sum(t.chunks)
    ]

    # Per-task risk: 1 when late/unscheduled, otherwise decays with slack,
    # scaled by how uncertain the user's estimates are.
    scale = 24 * 60 * (1 + cfg.velocity_cv)
    risk = {}
    for tid, t in tasks.items():
        if placed[tid] < sum(t.chunks):
            risk[tid] = 1.0
        elif t.deadline is None:
            risk[tid] = 0.0
        else:
            slack = t.deadline - finish[tid]
            risk[tid] = 1.0 if slack < 0 else math.exp(-slack / scale)

    day_metrics = []
    for d in range(cfg.horizon_days):
        capacity = sum(b - a for a, b in problem.initial_free[d])
        window = (cfg.work_end - cfg.work_start) if (day0 + timedelta(days=d)).weekday() in cfg.work_days else 0
        day_blocks = [p for p in state.placements if p[2] // DAY == d]
        minutes = sum(e - s for _t, _i, s, e in day_blocks)
        day_risk = (
            sum(risk[t] * (e - s) for t, _i, s, e in day_blocks) / minutes if minutes else 0.0
        )
        limit = min(capacity, cfg.max_daily_minutes) if capacity else 0
        day_metrics.append({
            "date": (day0 + timedelta(days=d)).isoformat(),
            "scheduled_minutes": minutes,
            "capacity_minutes": capacity,
            "busy_minutes": max(0, window - capacity),
            "load_ratio": round(minutes / limit, 3) if limit else 0.0,
            "risk": round(day_risk, 3),
            "risk_level": "high" if day_risk >= 0.6 else "medium" if day_risk >= 0.3 else "low",
            "blocks": len(day_blocks),
        })

    kept_set = {(tid, s, e) for tid, _i, s, e in state.placements}
    horizon = problem.now_abs + cfg.churn_horizon_hours * 60
    moved_near = sum(1 for tid, s, e in existing_abs
                     if problem.now_abs <= s < horizon and (tid, s, e) not in kept_set)
    meta = PROFILES[profile]
    return {
        "key": profile,
        "label": meta["label"],
        "description": meta["description"],
        "reward": round(reward, 4),
        "components": {k: round(v, 4) for k, v in comps.items()},
        "blocks": blocks,
        "unscheduled": unscheduled,
        "late_blocks": sum(1 for b in blocks if b["late"]),
        "moved_near_blocks": moved_near,
        "day_metrics": day_metrics,
    }
