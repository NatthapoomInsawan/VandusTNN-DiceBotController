from __future__ import annotations

import time
from typing import Callable

from bot.models import SkillOption

DEFAULT_TTL_SECONDS = 60.0


class SkillCache:
    def __init__(self, ttl: float = DEFAULT_TTL_SECONDS, clock: Callable[[], float] = time.monotonic):
        self._ttl = ttl
        self._clock = clock
        self._skills: list[SkillOption] | None = None
        self._stored_at = 0.0

    def fresh(self) -> list[SkillOption] | None:
        """The cached list if it is younger than the TTL, else None."""
        if self._skills is not None and self._clock() - self._stored_at < self._ttl:
            return self._skills
        return None

    def stale(self) -> list[SkillOption] | None:
        """The last list stored, however old (a fallback while Sheets fails)."""
        return self._skills

    def store(self, skills: list[SkillOption]) -> None:
        self._skills = list(skills)
        self._stored_at = self._clock()
