"""Reviewed SSE and SZSE closures, with continuous auction hours in Shanghai."""
from datetime import datetime, time
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")

# Inclusive weekday closures from the annual exchange notices linked in CONTRACT.md.
CLOSURES = {
    2026: (
        ("01-01", "01-02"), ("02-16", "02-23"), ("04-06", "04-06"),
        ("05-01", "05-05"), ("06-19", "06-19"), ("09-25", "09-25"),
        ("10-01", "10-07"),
    ),
    2027: (
        ("01-01", "01-01"), ("02-05", "02-12"), ("04-05", "04-05"),
        ("05-03", "05-05"), ("06-09", "06-09"), ("09-15", "09-15"),
        ("10-01", "10-07"),
    ),
}


def shanghai_time(epoch_ms):
    return datetime.fromtimestamp(epoch_ms / 1000, SHANGHAI)


def session_state(now):
    closures = CLOSURES.get(now.year)
    if closures is None:
        return "calendar_unknown"
    day = now.strftime("%m-%d")
    if now.weekday() >= 5 or any(start <= day <= end for start, end in closures):
        return "closed"
    clock = now.time()
    if time(9, 30) <= clock < time(11, 30) or time(13) <= clock < time(14, 57):
        return "continuous"
    if time(11, 30) <= clock < time(13):
        return "lunch_break"
    return "closed"
