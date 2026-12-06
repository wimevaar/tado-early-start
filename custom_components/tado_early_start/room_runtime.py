"""Pure opportunity ordering and relative timer bounds."""

from datetime import timedelta


def timer_minutes(now, expires):
    """Leave a 30-second allowance before the desired tado handoff."""
    remaining = (expires - now - timedelta(seconds=30)).total_seconds()
    return max(0, min(15, int(remaining // 60)))


def select_opportunity(candidates, manual_windows, now):
    """Order ready manual work before calendar rises and reserve overlaps."""
    if not candidates:
        return None
    calendar, ready, key = min(candidates)
    if calendar and any(start < ready and now < end for start, end in manual_windows):
        return None
    return key
