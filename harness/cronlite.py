"""A 5-field cron matcher in ~50 lines, with no dependencies.

Supports:  *   */n   a   a-b   a-b/n   and comma lists of those.
Fields:    minute hour day-of-month month day-of-week   (dow: 0=Sunday)

Deliberately hand-rolled: the assignment is about building the harness, and
one fewer dependency is one fewer thing to install on a grading machine.
"""
from datetime import datetime

_BOUNDS = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 6)]


def _expand(field: str, lo: int, hi: int) -> set[int]:
    values: set[int] = set()
    for part in field.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            part, step_s = part.split("/", 1)
            step = int(step_s)
            if step < 1:
                raise ValueError("step must be >= 1")
        if part in ("*", ""):
            start, end = lo, hi
        elif "-" in part:
            a, b = part.split("-", 1)
            start, end = int(a), int(b)
        else:
            start = end = int(part)
        if start < lo or end > hi or start > end:
            raise ValueError(f"field out of range: {part}")
        values.update(range(start, end + 1, step))
    if not values:
        raise ValueError("empty cron field")
    return values


def parse(expr: str) -> list[set[int]]:
    fields = expr.split()
    if len(fields) != 5:
        raise ValueError("cron needs exactly 5 fields: m h dom mon dow")
    return [_expand(f, lo, hi) for f, (lo, hi) in zip(fields, _BOUNDS)]


def matches(expr: str, when: datetime) -> bool:
    """True if `when` (minute precision) satisfies the expression."""
    minute, hour, dom, mon, dow = parse(expr)
    # cron dow: 0 = Sunday; python weekday(): 0 = Monday
    py_dow = (when.weekday() + 1) % 7
    return (
        when.minute in minute
        and when.hour in hour
        and when.day in dom
        and when.month in mon
        and py_dow in dow
    )


def is_valid(expr: str) -> bool:
    try:
        parse(expr)
        return True
    except Exception:
        return False
