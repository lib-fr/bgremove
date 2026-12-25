"""How many pictures each visitor without an account may process.

In Cabanon, anyone may use the page under ``/public/``. Cabanon names each
visitor with a code made from their address (``x-cabanon-visitor``), never the
address itself. Each picture is one row, dropped after a week.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger("bgremove.quota")

HOUR = 3600
WEEK = 7 * 24 * HOUR


@dataclass(frozen=True)
class Usage:
    """What a visitor has left, and how long until they may go on if nothing."""

    hour_limit: int
    hour_left: int
    week_limit: int
    week_left: int
    retry_after: int

    @property
    def exhausted(self) -> bool:
        return self.retry_after > 0


class Quota:
    """Counts pictures over the last hour and the last seven days."""

    def __init__(self, path: str, per_hour: int, per_week: int) -> None:
        self.per_hour = per_hour
        self.per_week = per_week
        # Calls take microseconds; one connection behind a lock also makes
        # "check, then count" one step.
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS pictures (visitor TEXT NOT NULL, at REAL NOT NULL)"
        )
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS pictures_visitor ON pictures (visitor, at)"
        )
        self._db.execute("CREATE INDEX IF NOT EXISTS pictures_at ON pictures (at)")

    def usage(self, visitor: str, now: Optional[float] = None) -> Usage:
        with self._lock:
            return self._usage(visitor, time.time() if now is None else now)

    def take(self, visitor: str, now: Optional[float] = None) -> Usage:
        """Count one picture, unless the visitor has none left."""
        now = time.time() if now is None else now
        with self._lock:
            before = self._usage(visitor, now)
            if before.exhausted:
                return before
            self._db.execute("DELETE FROM pictures WHERE at <= ?", (now - WEEK,))
            self._db.execute("INSERT INTO pictures VALUES (?, ?)", (visitor, now))
            return before

    def _usage(self, visitor: str, now: float) -> Usage:
        times = [
            at
            for (at,) in self._db.execute(
                "SELECT at FROM pictures WHERE visitor = ? AND at > ? ORDER BY at DESC",
                (visitor, now - WEEK),
            )
        ]
        in_hour = sum(at > now - HOUR for at in times)
        wait = 0.0
        # Room comes back when the oldest of the last `limit` pictures ends.
        for limit, used, window in (
            (self.per_hour, in_hour, HOUR),
            (self.per_week, len(times), WEEK),
        ):
            if used >= limit:
                wait = max(wait, times[limit - 1] + window - now if limit else window)
        return Usage(
            hour_limit=self.per_hour,
            hour_left=max(0, self.per_hour - in_hour),
            week_limit=self.per_week,
            week_left=max(0, self.per_week - len(times)),
            retry_after=int(wait) + 1 if wait > 0 else 0,
        )


def from_env() -> Optional[Quota]:
    """The quota, where ``BGREMOVE_QUOTA_DB`` names its file; otherwise nobody
    gets the public page. The admin's limits come in ``CABANON_CONFIG``."""
    path = os.environ.get("BGREMOVE_QUOTA_DB")
    if not path:
        return None
    try:
        config = json.loads(os.environ.get("CABANON_CONFIG") or "{}")
    except ValueError:
        logger.exception("CABANON_CONFIG is not JSON; using the default quota.")
        config = {}
    return Quota(
        path,
        per_hour=int(config.get("publicPerHour", 50)),
        per_week=int(config.get("publicPerWeek", 200)),
    )
