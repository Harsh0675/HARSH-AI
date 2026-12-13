import time
from collections import deque


class RateLimiter:
    """In-memory sliding window. Counts reset when the server restarts."""

    def __init__(self, per_minute: int, per_day: int):
        self.per_minute = per_minute
        self.per_day = per_day
        self.reset()

    def reset(self) -> None:
        self.visitors: dict[str, deque[float]] = {}
        self.everyone: deque[float] = deque()

    def allow(self, visitor: str) -> bool:
        now = time.monotonic()
        while self.everyone and now - self.everyone[0] >= 86400:
            self.everyone.popleft()
        if len(self.everyone) >= self.per_day:
            return False
        recent = self.visitors.setdefault(visitor, deque())
        while recent and now - recent[0] >= 60:
            recent.popleft()
        if len(recent) >= self.per_minute:
            return False
        recent.append(now)
        self.everyone.append(now)
        return True
