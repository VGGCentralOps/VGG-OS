"""As-at / period chrome for bank governance screens.

Feeds are not live yet, so changing period only updates labels and query state.
Money-in/out and bank-as-at figures stay 0 / Not available until Mono or statements land.
"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import Request

AS_OF_CHOICES = (
    ("today", "Today"),
    ("last_week", "Last week"),
    ("last_month", "Last month"),
    ("month_end", "Month-end"),
    ("last_30", "Last 30 days"),
    ("custom", "Custom range"),
)

AS_OF_LABELS = dict(AS_OF_CHOICES)


@dataclass(frozen=True)
class PeriodView:
    key: str
    label: str
    money_in_text: str = "0"
    money_out_text: str = "0"
    money_note: str = "Not available until bank feeds are live"
    tx_count: int = 0


def read_as_of(request: Request, default: str = "today") -> PeriodView:
    raw = (request.query_params.get("as_at") or default).strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "today": "today",
        "lastweek": "last_week",
        "last_week": "last_week",
        "lastmonth": "last_month",
        "last_month": "last_month",
        "monthend": "month_end",
        "month_end": "month_end",
        "last30": "last_30",
        "last_30": "last_30",
        "last_30_days": "last_30",
        "custom": "custom",
        "custom_range": "custom",
    }
    key = aliases.get(raw, default if default in AS_OF_LABELS else "today")
    label = AS_OF_LABELS.get(key, "Today")
    return PeriodView(
        key=key,
        label=label,
        money_in_text="0",
        money_out_text="0",
        money_note=f"{label}: not available until bank feeds are live",
        tx_count=0,
    )


def as_of_query(period: PeriodView) -> str:
    return f"as_at={period.key}"
