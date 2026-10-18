"""Batch publish schedule: a start date, publish time(s), a time zone and the weekdays to
post on; every ticked video gets the next free slot ("2 4 6 7 CN" at 21:00 UTC+7 ->
Mon, Wed, Fri, Sat, Sun 21:00). Slots can continue after the last video already
scheduled on the channel, so batch after batch keeps the rhythm."""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone

from .youtube_upload import load_history


# Vietnamese weekday names: Thứ 2 = Monday ... Chủ nhật (CN, also "8") = Sunday.
WEEKDAYS = ("T2", "T3", "T4", "T5", "T6", "T7", "CN")
WEEKDAYS_EN = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
DEFAULT_OFFSET = 7.0
TIMEZONES = {
    f"UTC{'+' if hours >= 0 else '-'}{abs(hours):g}"
    + {7: " (Việt Nam)", 8: " (Singapore)", 9: " (Nhật, Hàn)", 0: " (London)", -5: " (New York)", -8: " (Los Angeles)"}.get(hours, ""): float(hours)
    for hours in (-8, -7, -6, -5, -4, -3, 0, 1, 2, 3, 4, 5, 5.5, 6, 7, 8, 9, 10, 11, 12)
}
MAX_DAYS_AHEAD = 3 * 366


def parse_days(text: str) -> set[int]:
    """'2 4 6 7 8' / '3,5,6,7' / 'T2 T4 CN' -> {0, 2, 4, 5, 6} (Python weekday numbers)."""
    days: set[int] = set()
    for token in re.split(r"[\s,;/.-]+", text.strip().lower()):
        token = token.removeprefix("thứ").removeprefix("thu").removeprefix("t").strip()
        if not token:
            continue
        if token in {"cn", "8", "chủnhật", "chunhat", "sun"} or "nhật" in token:
            days.add(6)
        elif token.isdigit() and 2 <= int(token) <= 7:
            days.add(int(token) - 2)
        else:
            raise ValueError(f"Không hiểu thứ '{token}'. Dùng 2-7 và CN (hoặc 8), ví dụ: 2 4 6 7 CN")
    return days


def format_days(days: set[int]) -> str:
    return " ".join(WEEKDAYS[day].removeprefix("T") if day < 6 else "CN" for day in sorted(days))


def parse_times(text: str) -> list[time]:
    """'21:00' / '21h' / '12h30, 21:00' -> sorted times."""
    times: list[time] = []
    for token in re.split(r"[\s,;]+", text.strip().lower()):
        if not token:
            continue
        match = re.fullmatch(r"(\d{1,2})(?:[:h](\d{2})?)?h?", token)
        if not match or int(match.group(1)) > 23 or int(match.group(2) or 0) > 59:
            raise ValueError(f"Giờ '{token}' không hợp lệ. Ví dụ: 21:00 hoặc 12:00, 21:00")
        value = time(int(match.group(1)), int(match.group(2) or 0))
        if value not in times:
            times.append(value)
    if not times:
        raise ValueError("Nhập giờ đăng, ví dụ 21:00.")
    return sorted(times)


def parse_date(text: str) -> date:
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m"):
        try:
            value = datetime.strptime(text.strip(), fmt)
        except ValueError:
            continue
        if fmt == "%d/%m":
            value = value.replace(year=date.today().year)
        return value.date()
    raise ValueError("Ngày bắt đầu phải dạng YYYY-MM-DD hoặc DD/MM/YYYY, ví dụ 2026-10-20.")


def tz_of(offset_hours: float) -> timezone:
    return timezone(timedelta(hours=offset_hours))


def build_slots(
    count: int,
    start: date,
    days: set[int],
    times: list[time],
    offset_hours: float,
    after: datetime | None = None,
    now: datetime | None = None,
) -> list[datetime]:
    """The next `count` publish moments from `start`, only on `days`, later than `after`
    and at least 15 minutes from now (YouTube refuses past times)."""
    if count <= 0:
        return []
    days = days or set(range(7))
    zone = tz_of(offset_hours)
    floor = (now or datetime.now(timezone.utc)) + timedelta(minutes=15)
    if after is not None and after > floor:
        floor = after + timedelta(seconds=1)
    slots: list[datetime] = []
    for step in range(MAX_DAYS_AHEAD):
        day = start + timedelta(days=step)
        if day.weekday() not in days:
            continue
        for moment in times:
            slot = datetime.combine(day, moment, tzinfo=zone)
            if slot >= floor:
                slots.append(slot)
                if len(slots) == count:
                    return slots
    raise ValueError("Không xếp đủ lịch trong 3 năm tới. Kiểm tra lại thứ / ngày bắt đầu.")


def describe(slot: datetime, english: bool = False) -> str:
    names = WEEKDAYS_EN if english else WEEKDAYS
    return f"{names[slot.weekday()]} {slot:%d/%m/%Y %H:%M}"


def last_scheduled(channel_id: str, channel: str = "") -> datetime | None:
    """Latest publish time this tool scheduled on the channel (from the upload history)."""
    latest: datetime | None = None
    for entry in load_history().values():
        if not isinstance(entry, dict) or not entry.get("publish_at"):
            continue
        if entry.get("channel_id") != channel_id and not (channel and entry.get("channel") == channel):
            continue
        try:
            when = datetime.fromisoformat(str(entry["publish_at"]))
        except ValueError:
            continue
        if latest is None or when > latest:
            latest = when
    return latest
