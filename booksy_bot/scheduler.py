"""When to check: the normal interval and the booking-opening window (FAST_WINDOW) with its faster pace."""
import os
import random
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

PRECHECK_S = 3600          # tokens are checked this long before the window


def _easter(y: int) -> date:
    """Gregorian Easter Sunday (anonymous algorithm)."""
    a, b, c = y % 19, y // 100, y % 100
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(y, month, day + 1)


def first_workday(y: int, month: int) -> date:
    """First Mon-Fri of the month that is not a Polish public holiday (only those that can fall in its first days)."""
    e = _easter(y)
    holidays = {date(y, 1, 1), date(y, 1, 6), date(y, 5, 1), date(y, 5, 3), date(y, 11, 1),
                e + timedelta(days=1), e + timedelta(days=60)}       # Easter Monday, Corpus Christi
    d = date(y, month, 1)
    while d.weekday() >= 5 or d in holidays:
        d += timedelta(days=1)
    return d


def interval() -> tuple[float, float]:
    lo, _, hi = os.environ.get("CHECK_MINUTES", "5-10").partition("-")
    lo_m = float(lo)
    hi_m = float(hi or lo)
    if lo_m < 2:
        raise SystemExit("CHECK_MINUTES: minimum 2 minutes – more often risks a ban")
    return lo_m * 60, hi_m * 60


@dataclass(frozen=True)
class FastWindow:
    """When a salon opens bookings (e.g. days 1-3 of the month, 19:55-20:35): check autobook monitors every few seconds."""
    first_day: int
    last_day: int
    start: time
    end: time
    seconds: float
    workday: bool = False          # 'R': only the first working day of the month (days ignored)

    @classmethod
    def parse(cls, text: str) -> "FastWindow":
        """'1-3 19:55-20:35 10' = days of month, local time range, seconds between checks; 'R …' = first working day."""
        try:
            days, hours, secs = text.split()
            workday = days.upper() == "R"
            d1, _, d2 = ("1" if workday else days).partition("-")
            h1, h2 = hours.split("-")
            w = cls(int(d1), int(d2 or d1), time.fromisoformat(h1.zfill(5)), time.fromisoformat(h2.zfill(5)), float(secs),
                    workday)
        except ValueError:
            raise SystemExit(f"FAST_WINDOW: expected e.g. '1-3 19:55-20:35 10', got {text!r}") from None
        if w.seconds < 5:
            raise SystemExit("FAST_WINDOW: minimum 5 seconds – more often risks a ban")
        if not (1 <= w.first_day <= w.last_day <= 31 and w.start < w.end):
            raise SystemExit(f"FAST_WINDOW: bad days or hours in {text!r}")
        return w

    @property
    def days(self) -> str:
        return "1. dzień roboczy" if self.workday else f"dni {self.first_day}–{self.last_day}"

    def is_day(self, d: date) -> bool:
        return d == first_workday(d.year, d.month) if self.workday else self.first_day <= d.day <= self.last_day

    def active(self, now: datetime) -> bool:
        return self.is_day(now.date()) and self.start <= now.time() < self.end

    def seconds_to_start(self, now: datetime) -> float | None:
        """Seconds until today's window opens; None if it is not a window day or it already started."""
        if not self.is_day(now.date()) or now.time() >= self.start:
            return None
        return (datetime.combine(now.date(), self.start, tzinfo=now.tzinfo) - now).total_seconds()

    def next_start(self, now: datetime) -> datetime | None:
        """Start of the window running now or of the next one; None if no day in the next ~2 months fits."""
        for d in range(62):
            day = now.date() + timedelta(days=d)
            if self.is_day(day) and datetime.combine(day, self.end, tzinfo=now.tzinfo) > now:
                return datetime.combine(day, self.start, tzinfo=now.tzinfo)
        return None

    def precheck_due(self, now: datetime) -> bool:
        """The last hour before today's window: time to check tokens."""
        to_start = self.seconds_to_start(now)
        return to_start is not None and to_start <= PRECHECK_S


def next_delay(now: datetime, min_s: float, max_s: float, window: FastWindow | None) -> float:
    if window and window.active(now):
        return window.seconds * random.uniform(0.7, 1.3)        # jitter: not a fixed machine rhythm
    delay = random.uniform(min_s, max_s)
    to_start = window and window.seconds_to_start(now)
    if to_start is None:
        return delay
    if to_start > PRECHECK_S:
        to_start -= PRECHECK_S                                 # first stop: the token check an hour before
    return min(delay, to_start)                                # wake up exactly when the window opens
