"""One incident per volume. Time is injected so scenarios need no sleeping."""

from dataclasses import dataclass, field

GIB = 1024**3
LEVELS = ("normal", "warning", "high", "critical")


@dataclass
class State:
    samples: list = field(default_factory=list)
    warning_since: int | None = None
    high_since: int | None = None
    clear_since: int | None = None
    opened: int | None = None
    peak: int = 0
    reason: str = ""
    retry_notice: bool = False
    investigation_hold: bool = False

    @classmethod
    def restore(cls, data):
        if not isinstance(data, dict) or set(cls.__annotations__) - data.keys() - {
            "investigation_hold"
        }:
            raise ValueError("incomplete saved monitor state")
        state = cls(**data)
        if not (
            isinstance(state.samples, list)
            and 1 <= len(state.samples) <= 3602
            and all(
                isinstance(row, list)
                and len(row) == 2
                and all(type(v) is int and 0 <= v < 2**64 for v in row)
                and row[0] < 2**35
                for row in state.samples
            )
            and all(
                v is None or type(v) is int
                for v in (state.warning_since, state.high_since, state.clear_since, state.opened)
            )
            and type(state.peak) is int
            and 0 <= state.peak < len(LEVELS)
            and isinstance(state.reason, str)
            and len(state.reason) < 128
            and (not state.reason or state.reason.isprintable())
            and type(state.retry_notice) is bool
            and type(state.investigation_hold) is bool
            and all(
                0 < b[0] - a[0] <= 120
                for a, b in zip(state.samples, state.samples[1:], strict=False)
            )
            and state.samples[-1][0] - state.samples[0][0] < 3720
            and all(
                t is None or 0 <= t <= state.samples[-1][0]
                for t in (state.warning_since, state.high_since, state.clear_since)
            )
            and (state.opened is None or 0 <= state.opened < 2**35)
            and bool(state.peak) == (state.opened is not None)
            and state.reason
            in {
                0: ("",),
                1: ("below 35 GiB for 15 minutes", "lost over 15 GiB in an hour"),
                2: ("below 20 GiB for 5 minutes",),
                3: ("below 10 GiB",),
            }[state.peak]
        ):
            raise ValueError("invalid saved monitor state")
        now, free = state.samples[-1]
        start, initial = state.samples[0]
        rapid = now - start >= 3600 and initial - free > 15 * GIB
        for threshold, since, delay, level in (
            (35 * GIB, state.warning_since, 900, 1),
            (20 * GIB, state.high_since, 300, 2),
        ):
            expected = None
            for ts, value in state.samples:
                if value >= threshold:
                    expected = None
                elif expected is None:
                    expected = ts
            if since is not None and since < start and now - start < 3600:
                raise ValueError("pressure timer predates available history")
            if expected != (None if since is None else max(start, since)):
                raise ValueError("invalid pressure timer")
            if since is not None and now - since >= delay and state.peak < level:
                raise ValueError("missing pressure incident")
        if state.high_since is not None and (
            state.warning_since is None or state.warning_since > state.high_since
        ):
            raise ValueError("invalid pressure timer order")
        clearing = bool(state.peak or state.investigation_hold) and free >= 40 * GIB and not rapid
        if (
            clearing != (state.clear_since is not None)
            or (
                state.clear_since is not None
                and (
                    now - state.clear_since >= 300
                    or state.clear_since not in {t for t, _ in state.samples}
                    or any(v < 40 * GIB for t, v in state.samples if t >= state.clear_since)
                )
            )
            or (free < 10 * GIB and state.peak != 3)
            or (rapid and not state.peak)
        ):
            raise ValueError("inconsistent saved incident")
        return state

    def observe(self, now: int, free: int) -> str | None:
        """Report opening, escalation or recovery. A gap cancels pending timers."""
        if self.samples and not 0 < now - self.samples[-1][0] <= 120:
            self.samples.clear()
            self.warning_since = self.high_since = self.clear_since = None
        self.samples.append((now, free))
        # Keep the nearest observation at least one hour old, never extrapolate.
        while len(self.samples) > 1 and self.samples[1][0] <= now - 3600:
            self.samples.pop(0)
        start, previous = self.samples[0]
        rapid = now - start >= 3600 and previous - free > 15 * GIB

        def elapsed(since, condition):
            if condition:
                return since if since is not None else now
            return None

        self.warning_since = elapsed(self.warning_since, free < 35 * GIB)
        self.high_since = elapsed(self.high_since, free < 20 * GIB)
        self.clear_since = elapsed(
            self.clear_since,
            (self.peak or self.investigation_hold) and free >= 40 * GIB and not rapid,
        )
        if self.clear_since is not None and now - self.clear_since >= 300:
            self.investigation_hold = False
            self.opened = self.clear_since = None
            if not self.peak:
                return None
            self.peak = 0
            self.reason = ""
            return "resolved"

        if free < 10 * GIB:
            level, reason = 3, "below 10 GiB"
        elif self.high_since is not None and now - self.high_since >= 300:
            level, reason = 2, "below 20 GiB for 5 minutes"
        elif self.warning_since is not None and now - self.warning_since >= 900:
            level, reason = 1, "below 35 GiB for 15 minutes"
        elif rapid:
            level, reason = 1, "lost over 15 GiB in an hour"
        else:
            return None
        if level <= self.peak:
            return None
        if not self.peak:
            self.opened = now
        self.reason = reason
        self.peak = level
        return LEVELS[level]
