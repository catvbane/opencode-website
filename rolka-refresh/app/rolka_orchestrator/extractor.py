"""Интеграция с GigaChat API. Локальной модели-фолбэка нет."""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import httpx
from gigachat import GigaChat
from gigachat.exceptions import (
    AuthenticationError,
    BadRequestError,
    ForbiddenError,
    ModelNotSpecifiedError,
    RateLimitError,
    ServerError,
)

from .catalog import Catalog
from .config import Settings
from .prompts import build_system_prompt, build_user_prompt
from .timeutil import canonical_iso, parse_dt

log = logging.getLogger(__name__)

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)

_NON_RETRYABLE = (
    AuthenticationError,
    ForbiddenError,
    BadRequestError,
    ModelNotSpecifiedError,
)


class ExtractionError(RuntimeError):
    """GigaChat недоступен или вернул непригодный ответ."""


def parse_json_object(raw: str) -> Any:
    text = (raw or "").strip()
    text = _FENCE_RE.sub("", text).strip()
    if not text:
        raise ValueError("пустой ответ")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # Ищем первый валидный JSON-объект/массив в тексте.
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(text):
        if ch not in "[{":
            continue
        try:
            value, _ = decoder.raw_decode(text[idx:])
            return value
        except json.JSONDecodeError:
            continue
    raise ValueError("в ответе нет корректного JSON")


def extract_response_text(response: Any) -> str:
    messages = getattr(response, "messages", None) or []
    for msg in reversed(messages):
        if getattr(msg, "role", None) != "assistant":
            continue
        content = getattr(msg, "content", None) or []
        if isinstance(content, str):
            return content
        parts = [getattr(part, "text", None) or "" for part in content]
        text = "".join(parts).strip()
        if text:
            return text
    # На всякий случай: некоторые ответы могут не иметь role='assistant'.
    for msg in reversed(messages):
        content = getattr(msg, "content", None) or ""
        if isinstance(content, str) and content.strip():
            return content.strip()
        if content:
            text = "".join(getattr(part, "text", None) or "" for part in content).strip()
            if text:
                return text
    return ""


def truncate_for_model(text: str, limit: int = 9000) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    head = int(limit * 0.55)
    tail = limit - head - 12
    return text[:head].rstrip() + "\n[…]\n" + text[-tail:].lstrip()


def _status_from_model(raw: Any) -> tuple[str | None, bool]:
    """Вернуть (статус, force_no_location)."""
    s = str(raw or "").strip().lower().replace("ё", "е")
    if not s:
        return None, False
    at_words = {
        "at",
        "arrived",
        "arrive",
        "located",
        "present",
        "stay",
        "stays",
        "there",
        "находится",
        "прибыл",
        "прибыла",
        "пришел",
        "пришла",
        "в локации",
        "остался",
        "осталась",
    }
    leave_words = {
        "left",
        "departed",
        "leaving",
        "leaves",
        "вышел",
        "вышла",
        "ушел",
        "ушла",
        "покинул",
        "покинула",
        "вышел из",
        "вышла из",
    }
    moving_words = {
        "moving",
        "move",
        "heading",
        "going",
        "goes",
        "направляется",
        "идет",
        "едет",
        "в пути",
        "пошел",
        "пошла",
        "поехал",
        "поехала",
        "направился",
        "направилась",
        "движется",
    }
    if s in at_words:
        return "at", False
    if s in leave_words:
        return "moving", True
    if s in moving_words:
        return "moving", False
    if s.startswith("at") or s.startswith("нах") or s.startswith("приб"):
        return "at", False
    if s.startswith("mov") or s.startswith("направ") or s.startswith("ид") or s.startswith("в пут"):
        return "moving", False
    return None, False


class GigaChatExtractor:
    def __init__(self, settings: Settings, catalog: Catalog):
        self.settings = settings
        self.catalog = catalog
        self._system = build_system_prompt(catalog)
        self._client: GigaChat | None = None
        self._last_call_monotonic = 0.0

    def _require_credentials(self) -> str:
        creds = self.settings.gigachat_credentials
        if not creds:
            raise ExtractionError(
                "Не задан ключ GigaChat. Добавьте GIGACHAT_CREDENTIALS в .env "
                "(ключ авторизации из developers.sber.ru) и повторите запуск."
            )
        return creds

    def __enter__(self) -> "GigaChatExtractor":
        creds = self._require_credentials()
        kwargs: dict[str, Any] = {
            "credentials": creds,
            "scope": self.settings.gigachat_scope,
            "model": self.settings.gigachat_model,
            "verify_ssl_certs": self.settings.gigachat_verify_ssl,
            "timeout": 90.0,
            "max_retries": 3,
            "retry_backoff_factor": 0.8,
        }
        ca = self.settings.gigachat_ca_bundle
        if ca.exists():
            kwargs["ca_bundle_file"] = str(ca)
        elif self.settings.gigachat_verify_ssl:
            log.warning(
                "CA-бандл %s не найден; используется системное хранилище сертификатов",
                ca,
            )
        self._client = GigaChat(**kwargs)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception:  # pragma: no cover - закрытие не должно ронять процесс
                pass

    @property
    def client(self) -> GigaChat:
        if self._client is None:
            raise ExtractionError("GigaChat-клиент не инициализирован")
        return self._client

    def _throttle(self) -> None:
        if self.settings.gigachat_delay <= 0:
            return
        elapsed = time.monotonic() - self._last_call_monotonic
        wait = self.settings.gigachat_delay - elapsed
        if wait > 0:
            time.sleep(wait)
        self._last_call_monotonic = time.monotonic()

    def _chat(self, messages: list[dict[str, Any]]) -> str:
        payload = {
            "model": self.settings.gigachat_model,
            "messages": messages,
            "temperature": 0.05,
            "max_tokens": 2048,
        }
        last_exc: Exception | None = None
        attempts = 3
        for attempt in range(1, attempts + 1):
            try:
                self._throttle()
                response = self.client.chat.create(payload)
                self._last_call_monotonic = time.monotonic()
                text = extract_response_text(response)
                if not text:
                    raise ExtractionError("GigaChat вернул пустой ответ")
                return text
            except _NON_RETRYABLE as exc:
                raise ExtractionError(
                    f"GigaChat отклонил запрос ({type(exc).__name__}): {str(exc)[:300]}"
                ) from exc
            except ExtractionError:
                raise
            except (RateLimitError, ServerError, httpx.TimeoutException, httpx.TransportError, OSError) as exc:
                last_exc = exc
                if attempt < attempts:
                    pause = 2.0 * attempt
                    log.warning(
                        "GigaChat временно недоступен (%s), повтор %s/%s через %.0f с",
                        type(exc).__name__,
                        attempt + 1,
                        attempts,
                        pause,
                    )
                    time.sleep(pause)
                    continue
                break
            except Exception as exc:  # сеть/SSL/неизвестная ошибка SDK
                last_exc = exc
                if attempt < attempts:
                    pause = 2.0 * attempt
                    log.warning(
                        "Ошибка запроса к GigaChat (%s), повтор %s/%s через %.0f с",
                        type(exc).__name__,
                        attempt + 1,
                        attempts,
                        pause,
                    )
                    time.sleep(pause)
                    continue
                break
        raise ExtractionError(
            f"Не удалось получить ответ GigaChat после {attempts} попыток: "
            f"{type(last_exc).__name__}: {str(last_exc)[:300]}"
        ) from last_exc

    def _batch_bounds(self, messages: list[dict[str, Any]]) -> tuple[Any, str]:
        times = [parse_dt(m.get("time")) for m in messages]
        times = [t for t in times if t is not None]
        if not times:
            from .timeutil import now_iso

            return None, now_iso()
        return min(times), max(times).isoformat(timespec="seconds")

    def _normalize_updates(
        self,
        raw_updates: Any,
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        if raw_updates is None:
            return []
        if not isinstance(raw_updates, list):
            raise ValueError("поле updates должно быть массивом")
        min_dt, default_time = self._batch_bounds(messages)
        max_dt = parse_dt(default_time)

        result: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_updates):
            if not isinstance(item, dict):
                continue
            char_raw = (
                item.get("character")
                or item.get("character_id")
                or item.get("name")
                or item.get("персонаж")
            )
            cid = self.catalog.resolve_character(str(char_raw or ""))
            if not cid:
                log.info("GigaChat: пропущено обновление с неизвестным персонажем %r", str(char_raw)[:60])
                continue

            status, force_no_location = _status_from_model(
                item.get("status") or item.get("action") or item.get("статус")
            )
            if status is None:
                continue

            loc_raw = item.get("location_id") or item.get("location") or item.get("локация")
            loc_id = None if force_no_location else self.catalog.resolve_location(loc_raw)
            if status == "at" and not loc_id:
                log.info("GigaChat: пропущено обновление 'at' без локации для %s", cid)
                continue
            if loc_id is not None and loc_id not in self.catalog.locations_by_id:
                continue

            time_raw = item.get("time") or item.get("timestamp") or item.get("время")
            dt = parse_dt(str(time_raw)) if time_raw else None
            if dt is None:
                stamp = default_time
            elif (min_dt is not None and dt < min_dt) or (max_dt is not None and dt > max_dt):
                # Время вне обрабатываемого фрагмента — не доверяем ему.
                stamp = default_time
            else:
                stamp = dt.isoformat(timespec="seconds")

            try:
                confidence = float(item.get("confidence", 0.8))
            except (TypeError, ValueError):
                confidence = 0.8
            confidence = max(0.0, min(1.0, confidence))
            if confidence < self.settings.min_confidence:
                log.info("GigaChat: пропущено малоконфидентное обновление для %s (%.2f)", cid, confidence)
                continue

            result.append(
                {
                    "character_id": cid,
                    "location_id": loc_id,
                    "status": status,
                    "time": stamp,
                    "confidence": confidence,
                    "_order": idx,
                }
            )
        result.sort(key=lambda u: ((parse_dt(u["time"]).timestamp() if parse_dt(u["time"]) else 0.0), u["_order"]))
        for upd in result:
            upd.pop("_order", None)
        return result

    def _parse_updates(self, raw_text: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        data = parse_json_object(raw_text)
        if isinstance(data, list):
            raw_updates = data
        elif isinstance(data, dict):
            raw_updates = data.get("updates")
            if raw_updates is None and isinstance(data.get("обновления"), list):
                raw_updates = data["обновления"]
        else:
            raise ValueError("ожидался JSON-объект или массив")
        return self._normalize_updates(raw_updates or [], messages)

    def extract_batch(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Извлечь обновления из одного пакета очищенных сообщений [{id,time,text}]."""
        self._require_credentials()
        if not messages:
            return []
        prepared = [
            {"id": m.get("id"), "time": m.get("time"), "text": truncate_for_model(str(m.get("text") or ""))}
            for m in messages
        ]
        user_prompt = build_user_prompt(prepared)
        chat_messages = [
            {"role": "system", "content": self._system},
            {"role": "user", "content": user_prompt},
        ]
        raw_text = self._chat(chat_messages)
        try:
            return self._parse_updates(raw_text, prepared)
        except (ValueError, TypeError, json.JSONDecodeError) as first_error:
            log.warning("GigaChat вернул невалидный JSON (%s), запрашиваю исправление", first_error)
            repair_messages = chat_messages + [
                {"role": "assistant", "content": raw_text[:4000]},
                {
                    "role": "user",
                    "content": (
                        "Предыдущий ответ не удалось разобрать как корректный JSON по схеме. "
                        "Верни ТОЛЬКО один JSON-объект {\"updates\": [...]} без markdown и пояснений."
                    ),
                },
            ]
            repaired = self._chat(repair_messages)
            try:
                return self._parse_updates(repaired, prepared)
            except (ValueError, TypeError, json.JSONDecodeError) as second_error:
                raise ExtractionError(
                    f"GigaChat вернул JSON, не соответствующий схеме: {second_error}"
                ) from second_error

    def check_connection(self) -> dict[str, Any]:
        """Проверить ключ, TLS и доступность модели (без обработки переписки)."""
        self._require_credentials()
        models = self.client.get_models()
        model_ids = [getattr(m, "id_", None) or getattr(m, "id", None) for m in (models.data or [])]
        raw = self._chat(
            [
                {"role": "system", "content": "Отвечай предельно кратко."},
                {"role": "user", "content": "Ответь одним словом: ок"},
            ]
        )
        return {
            "configured_model": self.settings.gigachat_model,
            "models": [m for m in model_ids if m],
            "model_available": self.settings.gigachat_model in model_ids if model_ids else None,
            "reply": raw.strip()[:120],
        }
