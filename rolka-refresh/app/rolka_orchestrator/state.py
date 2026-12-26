"""Приватное runtime-состояние и публичная проекция state.json.

В публичный state.json не попадают тексты сообщений, id сообщений MAX,
id пользователей MAX и никнеймы игроков — только персонажи, локации и время.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from .catalog import Catalog
from .timeutil import canonical_iso, now_iso, parse_dt

MAX_EVENTS_PRIVATE = 500
MAX_EVENTS_PUBLIC = 80
MAX_PROCESSED_IDS = 5000


class StateError(RuntimeError):
    """Ошибка чтения/проверки состояния."""


def empty_runtime(chat_id: int, catalog: Catalog) -> dict[str, Any]:
    stamp = now_iso()
    return {
        "version": 1,
        "chat_id": chat_id,
        "bootstrapped": False,
        "created_at": stamp,
        "updated_at": stamp,
        "last_message_id": None,
        "last_message_time": None,
        "locations": {c.id: None for c in catalog.characters},
        "events": [],
        "processed_message_ids": [],
    }


def validate_runtime(runtime: Any, catalog: Catalog) -> dict[str, Any]:
    if not isinstance(runtime, dict):
        raise StateError("runtime.json повреждён: ожидался объект")
    if runtime.get("version") != 1:
        raise StateError(f"runtime.json: неподдерживаемая версия {runtime.get('version')!r}")
    if not isinstance(runtime.get("locations"), dict):
        raise StateError("runtime.json повреждён: нет locations")
    if not isinstance(runtime.get("events"), list):
        raise StateError("runtime.json повреждён: нет events")
    if not isinstance(runtime.get("processed_message_ids"), list):
        raise StateError("runtime.json повреждён: нет processed_message_ids")
    # Добавляем новых персонажей каталога, не трогая уже накопленные данные.
    for c in catalog.characters:
        runtime["locations"].setdefault(c.id, None)
    return runtime


def load_runtime(path: Path, catalog: Catalog) -> dict[str, Any]:
    if not path.exists():
        raise StateError(f"Файл состояния не найден: {path}. Сначала выполните bootstrap.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise StateError(f"Не удалось прочитать {path}: {exc}") from exc
    return validate_runtime(data, catalog)


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def save_runtime(path: Path, runtime: dict[str, Any]) -> None:
    runtime["updated_at"] = now_iso()
    atomic_write_json(path, runtime)


def _event_seq(runtime: dict[str, Any]) -> int:
    events = runtime.get("events") or []
    if not events:
        return 1
    return int(events[-1].get("seq", 0)) + 1


def apply_updates(
    runtime: dict[str, Any],
    updates: list[dict[str, Any]],
    *,
    default_time: str,
) -> list[dict[str, Any]]:
    """Применить нормализованные обновления (character_id/location_id/status/time/confidence).

    Возвращает список реально изменённых состояний (для логов и счётчиков).
    Обновления с более старым временем, чем уже применённое, игнорируются.
    """
    changed: list[dict[str, Any]] = []
    def _sort_stamp(item: dict[str, Any]) -> float:
        dt = parse_dt(item.get("time"))
        return dt.timestamp() if dt is not None else 0.0

    ordered = sorted(enumerate(updates), key=lambda pair: (_sort_stamp(pair[1]), pair[0]))
    for _, upd in ordered:
        cid = upd.get("character_id")
        status = upd.get("status")
        loc_id = upd.get("location_id")
        if not cid or status not in {"at", "moving"}:
            continue
        if status == "at" and not loc_id:
            continue
        stamp = canonical_iso(upd.get("time"), default_time) or default_time
        dt = parse_dt(stamp)
        if dt is None:
            stamp = default_time
            dt = parse_dt(stamp)
        confidence = float(upd.get("confidence", 0.8) or 0.8)
        confidence = max(0.0, min(1.0, confidence))

        current = runtime["locations"].get(cid)
        if current:
            cur_dt = parse_dt(current.get("updated_at")) or parse_dt(current.get("since"))
            if dt is not None and cur_dt is not None and dt < cur_dt:
                # Более поздний факт уже учтён — не откатываем состояние назад.
                continue

        same = bool(
            current
            and current.get("status") == status
            and current.get("location_id") == loc_id
        )
        if same:
            assert current is not None
            if dt is not None:
                cur_dt = parse_dt(current.get("updated_at"))
                if cur_dt is None or dt >= cur_dt:
                    current["updated_at"] = stamp
                    current["confidence"] = max(confidence, float(current.get("confidence", 0)))
            continue

        from_loc = current.get("location_id") if current else None
        new_state = {
            "location_id": loc_id,
            "status": status,
            "since": stamp,
            "updated_at": stamp,
            "confidence": confidence,
        }
        runtime["locations"][cid] = new_state
        event = {
            "seq": _event_seq(runtime),
            "character_id": cid,
            "from_location_id": from_loc,
            "to_location_id": loc_id,
            "status": status,
            "at": stamp,
            "confidence": confidence,
        }
        runtime["events"].append(event)
        changed.append(event)

    if len(runtime["events"]) > MAX_EVENTS_PRIVATE:
        runtime["events"] = runtime["events"][-MAX_EVENTS_PRIVATE:]
    return changed


def _message_sort_key(message: dict[str, Any]) -> tuple[Any, int]:
    dt = parse_dt(message.get("time"))
    ms = message.get("time_ms")
    numeric = int(ms) if isinstance(ms, (int, float)) else 0
    return (dt.timestamp() if dt else 0.0, numeric)


def record_processed(runtime: dict[str, Any], messages: list[dict[str, Any]]) -> None:
    """Отметить сообщения обработанными и сдвинуть курсор только вперёд."""
    if not messages:
        return
    processed: list[int] = []
    seen: set[int] = set()
    for raw in runtime.get("processed_message_ids", []):
        try:
            val = int(raw)
        except (TypeError, ValueError):
            continue
        if val not in seen:
            seen.add(val)
            processed.append(val)

    last_id = runtime.get("last_message_id")
    last_time = runtime.get("last_message_time")

    def _ts(value: Any) -> float:
        dt = parse_dt(value)
        return dt.timestamp() if dt is not None else float("-inf")

    for msg in messages:
        try:
            mid = int(msg.get("id"))
        except (TypeError, ValueError):
            continue
        if mid not in seen:
            seen.add(mid)
            processed.append(mid)
        if last_id is None or mid > int(last_id):
            last_id = mid
        t = canonical_iso(msg.get("time"), None)
        if t and (last_time is None or _ts(t) >= _ts(last_time)):
            # Не откатываем курсор времени назад.
            last_time = t
    runtime["processed_message_ids"] = processed[-MAX_PROCESSED_IDS:]
    runtime["last_message_id"] = last_id
    runtime["last_message_time"] = last_time


def build_public_state(
    runtime: dict[str, Any],
    catalog: Catalog,
    *,
    published_at: str | None = None,
) -> dict[str, Any]:
    published = published_at or now_iso()
    characters: list[dict[str, Any]] = []
    latest_activity: str | None = None

    for c in catalog.characters:
        st = runtime["locations"].get(c.id)
        status = "unknown"
        loc_id: str | None = None
        since: str | None = None
        updated_at: str | None = None
        if isinstance(st, dict):
            status = st.get("status") if st.get("status") in {"at", "moving"} else "unknown"
            loc_id = st.get("location_id")
            if loc_id and loc_id not in catalog.locations_by_id:
                loc_id = None
            if status == "at" and not loc_id:
                status = "unknown"
            since = st.get("since")
            updated_at = st.get("updated_at")
        characters.append(
            {
                "id": c.id,
                "name": c.name,
                "role": c.role,
                "squad": c.squad,
                "location_id": loc_id,
                "location_name": catalog.location_name(loc_id),
                "status": status,
                "since": since,
                "updated_at": updated_at,
            }
        )
        for stamp in (updated_at, since):
            dt = parse_dt(stamp)
            if dt and (latest_activity is None or dt > (parse_dt(latest_activity) or dt)):
                latest_activity = stamp

    events: list[dict[str, Any]] = []
    for ev in (runtime.get("events") or [])[-MAX_EVENTS_PUBLIC:]:
        cid = ev.get("character_id")
        ch = catalog.characters_by_id.get(cid)
        if not ch:
            continue
        from_id = ev.get("from_location_id")
        to_id = ev.get("to_location_id")
        events.append(
            {
                "seq": ev.get("seq"),
                "character_id": cid,
                "character_name": ch.name,
                "squad": ch.squad,
                "from_location_id": from_id,
                "from_location_name": catalog.location_name(from_id),
                "to_location_id": to_id,
                "to_location_name": catalog.location_name(to_id),
                "status": ev.get("status"),
                "at": ev.get("at"),
            }
        )
        dt = parse_dt(ev.get("at"))
        if dt and (latest_activity is None or dt > (parse_dt(latest_activity) or dt)):
            latest_activity = ev.get("at")

    placed = sum(1 for c in characters if c["status"] == "at")
    moving = sum(1 for c in characters if c["status"] == "moving")
    unknown = sum(1 for c in characters if c["status"] == "unknown")

    notice: str | None = None
    if not runtime.get("bootstrapped"):
        notice = (
            "Карта подключена, но переписка ещё не обработана. "
            "После первой обработки здесь появятся персонажи и их перемещения."
        )
    elif placed == 0 and moving == 0:
        notice = (
            "Переписка обработана, но явных перемещений персонажей пока не найдено. "
            "Карта обновится автоматически, когда они появятся."
        )

    return {
        "version": 1,
        "published_at": published,
        "roleplay": {
            "title": "Summer camp",
            "camp": "Костёр",
            "source": "GigaChat",
        },
        "meta": {
            "bootstrapped": bool(runtime.get("bootstrapped")),
            "last_activity_at": latest_activity,
            "events_total": len(runtime.get("events") or []),
            "notice": notice,
        },
        "stats": {
            "total": len(characters),
            "on_map": placed,
            "moving": moving,
            "unknown": unknown,
        },
        "characters": characters,
        "events": events,
    }


def write_public_state(path: Path, runtime: dict[str, Any], catalog: Catalog) -> dict[str, Any]:
    public = build_public_state(runtime, catalog)
    atomic_write_json(path, public)
    return public


def runtime_summary(runtime: dict[str, Any], catalog: Catalog) -> dict[str, Any]:
    located = sum(
        1
        for st in runtime["locations"].values()
        if isinstance(st, dict) and st.get("status") == "at" and st.get("location_id")
    )
    moving = sum(
        1 for st in runtime["locations"].values() if isinstance(st, dict) and st.get("status") == "moving"
    )
    return {
        "bootstrapped": bool(runtime.get("bootstrapped")),
        "last_message_id": runtime.get("last_message_id"),
        "last_message_time": runtime.get("last_message_time"),
        "processed_messages": len(runtime.get("processed_message_ids") or []),
        "events": len(runtime.get("events") or []),
        "on_map": located,
        "moving": moving,
        "known_characters": located + moving,
        "total_characters": len(catalog.characters),
    }
