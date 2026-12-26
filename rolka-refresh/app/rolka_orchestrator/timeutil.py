"""Работа со временем: РП идёт по Москве (+03:00), публичные метки — ISO 8601."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

RP_TZ = timezone(timedelta(hours=3))


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=RP_TZ)
    return dt


def canonical_iso(value: str | None, fallback: str | None = None) -> str | None:
    dt = parse_dt(value)
    if dt is None:
        return fallback
    return dt.isoformat(timespec="seconds")


def iso_minus_minutes(value: str, minutes: int) -> str:
    dt = parse_dt(value)
    if dt is None:
        return value
    return (dt - timedelta(minutes=minutes)).isoformat(timespec="seconds")
