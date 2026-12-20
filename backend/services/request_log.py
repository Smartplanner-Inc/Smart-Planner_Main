"""Structured request metrics persisted to ``ai_request_metrics``.

Logging must never break a user request, so failures are swallowed (and
reported to the app logger) after rolling back only the metrics write.
"""

import time
from contextlib import contextmanager

from flask import current_app

import db


def log_request(user_id, endpoint, status, *, model=None, error_code=None, latency_ms=0,
                usage=None, mcts_iterations=None, reward_score=None, conn=None):
    usage = usage or {}
    conn = conn or db.get_db()
    try:
        conn.execute(
            """INSERT INTO ai_request_metrics
                   (user_id, endpoint, model, status, error_code, latency_ms,
                    prompt_tokens, completion_tokens, total_tokens,
                    mcts_iterations, reward_score)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                user_id, endpoint, model, status, error_code, int(latency_ms or 0),
                usage.get("prompt_tokens"), usage.get("completion_tokens"), usage.get("total_tokens"),
                mcts_iterations, None if reward_score is None else float(reward_score),
            ),
        )
        conn.commit()
    except Exception:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        current_app.logger.exception("Failed to write ai_request_metrics row")
    current_app.logger.info(
        "ai_request endpoint=%s user=%s status=%s code=%s model=%s latency_ms=%s "
        "tokens=%s iterations=%s reward=%s",
        endpoint, user_id, status, error_code, model, latency_ms,
        usage.get("total_tokens"), mcts_iterations, reward_score,
    )


class Timer:
    def __init__(self):
        self.started = time.perf_counter()

    @property
    def ms(self):
        return int((time.perf_counter() - self.started) * 1000)


@contextmanager
def timed():
    t = Timer()
    yield t
