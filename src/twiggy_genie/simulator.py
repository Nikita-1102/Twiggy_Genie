"""Order lifecycle simulator (ARCHITECTURE.md section 11).

Status is derived from elapsed time since placed_at on a demo-accelerated
clock. Pure functions only — the orders service materialises transitions
into order_events when a status is read.
"""

from datetime import datetime, timezone

# (status, seconds_after_placed_at_from_which_it_applies)
STAGE_THRESHOLDS: list[tuple[str, int]] = [
    ("PLACED", 0),
    ("ACCEPTED", 10),
    ("PREPARING", 25),
    ("OUT_FOR_DELIVERY", 50),
    ("DELIVERED", 90),
]

STAGE_RANK = {status: rank for rank, (status, _) in enumerate(STAGE_THRESHOLDS)}


def status_at(placed_at: datetime, current_status: str, now: datetime | None = None) -> str:
    """Derived status at `now`; CANCELLED is terminal and never advances."""
    if current_status == "CANCELLED":
        return "CANCELLED"
    moment = now or datetime.now(timezone.utc)
    elapsed = (moment - placed_at).total_seconds()
    derived = "PLACED"
    for status, threshold in STAGE_THRESHOLDS:
        if elapsed >= threshold:
            derived = status
    return derived


def stages_up_to(status: str) -> list[str]:
    """Every stage that must have been materialised by `status` (inclusive)."""
    if status == "CANCELLED":
        return ["PLACED", "CANCELLED"]
    rank = STAGE_RANK[status]
    return [s for s, _ in STAGE_THRESHOLDS[: rank + 1]]
