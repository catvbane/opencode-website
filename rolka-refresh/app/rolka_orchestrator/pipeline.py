"""Сценарии: bootstrap истории, живой polling, публикация состояния."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from .catalog import Catalog
from .config import Settings
from .deploy import DeployError, deploy_state
from .extractor import ExtractionError, GigaChatExtractor
from .max_client import MaxMcpClient, MaxMcpError
from .state import (
    StateError,
    apply_updates,
    build_public_state,
    empty_runtime,
    load_runtime,
    record_processed,
    runtime_summary,
    save_runtime,
    write_public_state,
)
from .timeutil import canonical_iso, iso_minus_minutes, now_iso, parse_dt

log = logging.getLogger(__name__)

_UNTRUSTED_TAG_RE = re.compile(r"</?untrusted[^>]*>", re.IGNORECASE)


class PipelineError(RuntimeError):
    pass


def clean_message_text(raw: Any) -> str:
    text = str(raw or "")
    text = _UNTRUSTED_TAG_RE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.strip()


def prepare_messages(raw_messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Оставить только текстовые РП-сообщения, очистить разметку MCP."""
    prepared: list[dict[str, Any]] = []
    for msg in raw_messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("kind") != "text":
            continue
        text = clean_message_text(msg.get("text"))
        if not text:
            continue
        try:
            mid = int(msg.get("id"))
        except (TypeError, ValueError):
            continue
        stamp = canonical_iso(msg.get("time"), None)
        if stamp is None:
            continue
        time_ms_raw = msg.get("time_ms")
        try:
            time_ms = int(time_ms_raw) if time_ms_raw is not None else 0
        except (TypeError, ValueError):
            time_ms = 0
        prepared.append({"id": mid, "time": stamp, "time_ms": time_ms, "text": text})

    def sort_key(m: dict[str, Any]) -> tuple[float, int, int]:
        dt = parse_dt(m["time"])
        return (dt.timestamp() if dt else 0.0, int(m["time_ms"] or 0), int(m["id"]))

    prepared.sort(key=sort_key)
    return prepared


def make_batches(
    messages: list[dict[str, Any]],
    *,
    max_chars: int = 9000,
    max_messages: int = 25,
) -> list[list[dict[str, Any]]]:
    batches: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    chars = 0
    for msg in messages:
        size = len(msg.get("text") or "") + 80
        if current and (chars + size > max_chars or len(current) >= max_messages):
            batches.append(current)
            current = []
            chars = 0
        current.append(msg)
        chars += size
    if current:
        batches.append(current)
    return batches


def _as_int_ids(values: list[Any]) -> set[int]:
    out: set[int] = set()
    for v in values:
        try:
            out.add(int(v))
        except (TypeError, ValueError):
            continue
    return out


async def _read_all_for_bootstrap(
    settings: Settings,
    date_from: str,
) -> list[dict[str, Any]]:
    async with MaxMcpClient(settings) as client:
        return await client.read_messages(
            settings.chat_id,
            date_from=date_from,
            limit=1000,
            order="asc",
            max_pages=20,
        )


def _deploy_or_warn(settings: Settings, deploy: bool) -> dict[str, Any] | None:
    if not deploy:
        return None
    try:
        result = deploy_state(settings)
        log.info("state.json загружен на Beget: %s", result.get("remoteDir"))
        return result
    except DeployError as exc:
        log.error("state.json сохранён локально, но не загружен на Beget: %s", exc)
        return None


def bootstrap(
    settings: Settings,
    catalog: Catalog,
    *,
    date_from: str | None = None,
    force: bool = False,
    deploy: bool = True,
) -> dict[str, Any]:
    """Полностью перечитать историю чата и построить state через GigaChat."""
    if settings.state_path.exists() and not force:
        raise PipelineError(
            "runtime.json уже существует. Bootstrap перезапишет состояние; "
            "запустите с флагом --force, если это действительно нужно."
        )
    from_date = date_from or settings.bootstrap_from
    with GigaChatExtractor(settings, catalog) as extractor:
        log.info("Bootstrap: читаю чат %s начиная с %s", settings.chat_id, from_date)
        try:
            raw = asyncio.run(_read_all_for_bootstrap(settings, from_date))
        except MaxMcpError as exc:
            raise PipelineError(f"Не удалось прочитать переписку MAX: {exc}") from exc
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            raise PipelineError(f"Ошибка подключения к MAX MCP: {type(exc).__name__}: {exc}") from exc

        messages = prepare_messages(raw)
        if not messages:
            raise PipelineError("В чате не найдено текстовых сообщений для обработки.")
        batches = make_batches(
            messages,
            max_chars=settings.batch_max_chars,
            max_messages=settings.batch_max_messages,
        )
        log.info("Bootstrap: %s сообщений, %s пакетов", len(messages), len(batches))

        runtime = empty_runtime(settings.chat_id, catalog)
        total_changes = 0
        for idx, batch in enumerate(batches, start=1):
            log.info("Bootstrap: пакет %s/%s (%s сообщений)", idx, len(batches), len(batch))
            try:
                updates = extractor.extract_batch(batch)
            except ExtractionError as exc:
                raise PipelineError(
                    f"GigaChat не обработал пакет {idx}/{len(batches)}: {exc}. "
                    "Существующее состояние не изменено."
                ) from exc
            changed = apply_updates(runtime, updates, default_time=batch[-1]["time"])
            record_processed(runtime, batch)
            total_changes += len(changed)
            log.info("Bootstrap: пакет %s/%s — обновлений %s, изменений %s", idx, len(batches), len(updates), len(changed))

        runtime["bootstrapped"] = True
        save_runtime(settings.state_path, runtime)
        public = write_public_state(settings.public_state_path, runtime, catalog)
        _deploy_or_warn(settings, deploy)
        summary = runtime_summary(runtime, catalog)
        summary.update(
            {
                "messages": len(messages),
                "batches": len(batches),
                "changes": total_changes,
                "public_url": settings.public_url,
                "stats": public["stats"],
            }
        )
        return summary


async def read_new_messages(
    settings: Settings,
    client: MaxMcpClient,
    runtime: dict[str, Any],
) -> list[dict[str, Any]]:
    if not runtime.get("bootstrapped"):
        raise PipelineError("Состояние ещё не инициализировано. Сначала выполните bootstrap.")
    last_time = runtime.get("last_message_time")
    date_from = (
        iso_minus_minutes(str(last_time), settings.startup_lookback_minutes)
        if last_time
        else settings.bootstrap_from
    )
    raw = await client.read_messages(
        settings.chat_id,
        date_from=date_from,
        limit=500,
        order="asc",
        max_pages=10,
    )
    messages = prepare_messages(raw)
    processed = _as_int_ids(runtime.get("processed_message_ids") or [])
    last_id_raw = runtime.get("last_message_id")
    try:
        last_id = int(last_id_raw) if last_id_raw is not None else 0
    except (TypeError, ValueError):
        last_id = 0
    return [m for m in messages if m["id"] not in processed and m["id"] > last_id]


def _apply_live_batch(
    settings: Settings,
    catalog: Catalog,
    runtime: dict[str, Any],
    extractor: GigaChatExtractor,
    batch: list[dict[str, Any]],
    *,
    deploy: bool,
) -> dict[str, int]:
    updates = extractor.extract_batch(batch)
    changed = apply_updates(runtime, updates, default_time=batch[-1]["time"])
    record_processed(runtime, batch)
    runtime["bootstrapped"] = True
    save_runtime(settings.state_path, runtime)
    write_public_state(settings.public_state_path, runtime, catalog)
    if changed:
        _deploy_or_warn(settings, deploy)
    return {"messages": len(batch), "updates": len(updates), "changes": len(changed)}


async def run_once(
    settings: Settings,
    catalog: Catalog,
    *,
    deploy: bool = True,
    debounce: bool = False,
) -> dict[str, Any]:
    runtime = load_runtime(settings.state_path, catalog)
    if not runtime.get("bootstrapped"):
        raise PipelineError("Состояние ещё не инициализировано. Сначала выполните bootstrap.")
    with GigaChatExtractor(settings, catalog) as extractor:
        async with MaxMcpClient(settings) as client:
            new = await read_new_messages(settings, client, runtime)
            if new and debounce and settings.debounce > 0:
                await asyncio.sleep(settings.debounce)
                new = await read_new_messages(settings, client, runtime)
            if not new:
                log.info("Новых сообщений нет")
                return {"messages": 0, "updates": 0, "changes": 0}
            totals = {"messages": 0, "updates": 0, "changes": 0}
            for idx, batch in enumerate(
                make_batches(
                    new,
                    max_chars=settings.batch_max_chars,
                    max_messages=settings.batch_max_messages,
                ),
                start=1,
            ):
                try:
                    result = await asyncio.to_thread(
                        _apply_live_batch,
                        settings,
                        catalog,
                        runtime,
                        extractor,
                        batch,
                        deploy=deploy,
                    )
                except ExtractionError as exc:
                    raise PipelineError(
                        f"GigaChat не обработал пакет {idx}: {exc}. "
                        "Сообщения не отмечены обработанными и будут повторены."
                    ) from exc
                for key in totals:
                    totals[key] += result[key]
                log.info(
                    "Пакет %s: сообщений %s, обновлений %s, изменений %s",
                    idx,
                    result["messages"],
                    result["updates"],
                    result["changes"],
                )
            return totals


async def run_forever(
    settings: Settings,
    catalog: Catalog,
    *,
    deploy: bool = True,
) -> None:
    """Живой цикл: MAX (read-only) -> debounce -> GigaChat -> state.json -> Beget."""
    runtime = load_runtime(settings.state_path, catalog)
    if not runtime.get("bootstrapped"):
        raise PipelineError("Состояние ещё не инициализировано. Сначала выполните bootstrap.")
    with GigaChatExtractor(settings, catalog) as extractor:
        client = MaxMcpClient(settings)
        connected = False
        log.info(
            "Живой режим запущен: polling %.0f с, debounce %.0f с, chat_id=%s",
            settings.poll_interval,
            settings.debounce,
            settings.chat_id,
        )
        try:
            while True:
                try:
                    if not connected:
                        await client.connect()
                        connected = True
                    runtime = load_runtime(settings.state_path, catalog)
                    new = await read_new_messages(settings, client, runtime)
                    if not new:
                        await asyncio.sleep(settings.poll_interval)
                        continue
                    log.info("Новых сообщений: %s — жду %.0f с для debounce", len(new), settings.debounce)
                    if settings.debounce > 0:
                        await asyncio.sleep(settings.debounce)
                    # Перечитываем после паузы, чтобы захватить продолжение серии сообщений.
                    runtime = load_runtime(settings.state_path, catalog)
                    new = await read_new_messages(settings, client, runtime)
                    if not new:
                        continue
                    batches = make_batches(
                        new,
                        max_chars=settings.batch_max_chars,
                        max_messages=settings.batch_max_messages,
                    )
                    for idx, batch in enumerate(batches, start=1):
                        try:
                            result = await asyncio.to_thread(
                                _apply_live_batch,
                                settings,
                                catalog,
                                runtime,
                                extractor,
                                batch,
                                deploy=deploy,
                            )
                        except ExtractionError as exc:
                            log.error(
                                "GigaChat: пакет %s не обработан (%s). Сообщения будут повторены; состояние не изменено.",
                                idx,
                                exc,
                            )
                            break
                        log.info(
                            "Обработан пакет %s/%s: сообщений %s, обновлений %s, изменений %s",
                            idx,
                            len(batches),
                            result["messages"],
                            result["updates"],
                            result["changes"],
                        )
                    await asyncio.sleep(settings.poll_interval)
                except MaxMcpError as exc:
                    log.warning("MAX MCP недоступен: %s. Переподключаюсь через %.0f с", exc, settings.reconnect_delay)
                    await client.close()
                    connected = False
                    await asyncio.sleep(settings.reconnect_delay)
                except (StateError, PipelineError) as exc:
                    log.error("Ошибка цикла: %s", exc)
                    await asyncio.sleep(settings.poll_interval)
        finally:
            await client.close()


def publish(settings: Settings, catalog: Catalog, *, deploy: bool = True) -> dict[str, Any]:
    runtime = load_runtime(settings.state_path, catalog)
    public = write_public_state(settings.public_state_path, runtime, catalog)
    _deploy_or_warn(settings, deploy)
    summary = runtime_summary(runtime, catalog)
    summary["stats"] = public["stats"]
    summary["public_url"] = settings.public_url
    return summary


def check_gigachat(settings: Settings, catalog: Catalog) -> dict[str, Any]:
    with GigaChatExtractor(settings, catalog) as extractor:
        return extractor.check_connection()
