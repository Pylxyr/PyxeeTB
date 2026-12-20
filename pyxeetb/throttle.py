"""Command throttling and usage counting.

Every built-in command reply is a chat message (and some are API calls), so one
chatter spamming `!points` — or a crowd all typing the same command — must not
turn into bot traffic. Throttled invocations are silent: replying to spam is also
traffic. Moderators and the broadcaster are exempt.

The same hook counts how often each command is actually used, so deciding whether
a command earns its keep is a matter of looking at the numbers (shown on /settings).
"""

from __future__ import annotations

import logging
import time
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass

from pyxeetb.cooldown import CooldownTracker
from pyxeetb.db import Database

log = logging.getLogger(__name__)

DEFAULT_USER_SECONDS = 5.0
# Channel-wide, a command answers at most this many times per window. A burst
# limit rather than a fixed gap: a single gap silently dropped every second viewer
# who typed the same command within a couple of seconds of someone else, which in
# a busy chat looks like the bot ignoring people.
DEFAULT_BURST = 4
DEFAULT_BURST_WINDOW_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class Limit:
    user_seconds: float = DEFAULT_USER_SECONDS
    burst: int = DEFAULT_BURST
    burst_window_seconds: float = DEFAULT_BURST_WINDOW_SECONDS


# Commands that cost a Twitch API call each get a longer leash (!clip keeps its own
# cooldown, which only starts once a clip was actually made).
OVERRIDES: dict[str, Limit] = {
    "followage": Limit(user_seconds=15.0, burst=1, burst_window_seconds=3.0),
}


class CommandThrottle:
    def __init__(
        self,
        overrides: dict[str, Limit] | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._overrides = OVERRIDES if overrides is None else overrides
        self._clock = clock
        self._cooldowns = CooldownTracker(clock)
        self._recent: dict[str, deque[float]] = {}

    def allow(self, command: str, user_id: str, *, exempt: bool = False) -> bool:
        """True if the command may run now (and records the use); False if this
        chatter used it too recently, or the channel as a whole already used it
        `burst` times inside the burst window."""
        if exempt:
            return True
        limit = self._overrides.get(command, Limit())
        user_key = f"{command}:{user_id}"
        if self._cooldowns.remaining(user_key, limit.user_seconds) > 0:
            return False
        now = self._clock()
        recent = self._recent.setdefault(command, deque())
        while recent and now - recent[0] >= limit.burst_window_seconds:
            recent.popleft()
        if len(recent) >= limit.burst:
            return False
        recent.append(now)
        self._cooldowns.mark(user_key)
        return True


class UsageCounter:
    """Counts command uses in memory and writes them to the database in batches."""

    def __init__(self) -> None:
        self._pending: Counter[str] = Counter()

    def record(self, command: str) -> None:
        self._pending[command] += 1

    async def flush(self, db: Database) -> None:
        if not self._pending:
            return
        batch, self._pending = dict(self._pending), Counter()
        try:
            await db.add_command_usage(batch)
        except Exception:
            self._pending.update(batch)  # keep the counts for the next flush
            log.warning("Couldn't save command usage counts (will retry).", exc_info=True)
