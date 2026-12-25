"""When downloads may run: the hours chosen in Settings, and how long to wait
before trying again after a network error."""

from __future__ import annotations

import time
from datetime import datetime, timedelta

# After a network error, each next try waits longer. Then it counts as failed.
RETRY_DELAYS = (60, 5 * 60, 20 * 60, 60 * 60)


def opens_at(start: str, end: str, now: float | None = None) -> float | None:
    """When the hours from `start` to `end` ("HH:MM", local time; they may pass
    midnight) next begin, or None if they include `now`."""
    at = datetime.fromtimestamp(time.time() if now is None else now)
    clock = f"{at:%H:%M}"
    if start == end or (start <= clock < end if start < end else clock >= start or clock < end):
        return None
    hour, minute = map(int, start.split(":"))
    opens = at.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if opens <= at:
        opens += timedelta(days=1)
    return opens.timestamp()
