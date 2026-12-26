"""CLI оркестратора: status / check-gigachat / bootstrap / run / publish."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from typing import Any

from .catalog import Catalog
from .config import Settings, load_settings
from .deploy import DeployError
from .extractor import ExtractionError
from .max_client import MaxMcpError
from .pipeline import (
    PipelineError,
    bootstrap,
    check_gigachat,
    publish,
    run_forever,
    run_once,
)
from .state import StateError, load_runtime, runtime_summary


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _status(settings: Settings, catalog: Catalog) -> dict[str, Any]:
    info: dict[str, Any] = {
        "project_root": str(settings.root),
        "chat_id": settings.chat_id,
        "slug": settings.slug,
        "public_url": settings.public_url or None,
        "beget_configured": bool(settings.beget_host and settings.beget_user and settings.beget_password),
        "gigachat_credentials_configured": settings.has_gigachat_credentials,
        "gigachat_model": settings.gigachat_model,
        "gigachat_scope": settings.gigachat_scope,
        "gigachat_ca_bundle": str(settings.gigachat_ca_bundle),
        "gigachat_ca_bundle_exists": settings.gigachat_ca_bundle.exists(),
        "max_mcp_script_exists": settings.max_mcp_script.exists(),
        "max_state_dir": str(settings.max_state_dir),
        "max_state_dir_ready": (settings.max_state_dir / "session.json").exists(),
        "public_state_exists": settings.public_state_path.exists(),
    }
    try:
        runtime = load_runtime(settings.state_path, catalog)
        info["runtime"] = runtime_summary(runtime, catalog)
        info["state_source"] = "runtime.json (обработан GigaChat)"
    except StateError:
        info["runtime"] = None
        info["state_source"] = "runtime.json отсутствует"
    return info


def _print_status(info: dict[str, Any]) -> None:
    print("Ролевая карта «Костёр» — статус")
    print(f"  Чат MAX:              {info['chat_id']}")
    print(f"  Секретный слаг:       {info['slug'] or 'НЕ ЗАДАН'}")
    print(f"  Публичный URL:        {info['public_url'] or 'не задан (ROLKA_PUBLIC_BASE_URL)'}")
    print(f"  Beget FTPS:           {'настроен' if info['beget_configured'] else 'НЕ НАСТРОЕН'}")
    print(f"  GigaChat ключ:        {'задан' if info['gigachat_credentials_configured'] else 'НЕ ЗАДАН'}")
    print(f"  GigaChat модель:      {info['gigachat_model']} ({info['gigachat_scope']})")
    print(f"  CA-бандл GigaChat:    {'есть' if info['gigachat_ca_bundle_exists'] else 'НЕТ'} — {info['gigachat_ca_bundle']}")
    print(f"  MAX MCP лаунчер:      {'есть' if info['max_mcp_script_exists'] else 'НЕТ'}")
    print(f"  MAX профиль оркестр.: {'готов' if info['max_state_dir_ready'] else 'НЕТ сессии'} — {info['max_state_dir']}")
    print(f"  web/state.json:       {'есть' if info['public_state_exists'] else 'нет'}")
    runtime = info.get("runtime")
    if not runtime:
        print("  Состояние:            runtime.json ещё не создан (нужен bootstrap)")
        return
    print("  Состояние:")
    print(f"    bootstrap:          {'да' if runtime['bootstrapped'] else 'нет'}")
    print(f"    последнее сообщение: {runtime['last_message_time']} (id {runtime['last_message_id']})")
    print(f"    обработано сообщений: {runtime['processed_messages']}")
    print(f"    событий:            {runtime['events']}")
    print(f"    на карте / в пути / всего: {runtime['on_map']} / {runtime['moving']} / {runtime['total_characters']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rolka-map",
        description="Локальный оркестратор ролевой карты лагеря «Костёр» (MAX read-only + GigaChat API).",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="подробные логи")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="показать настройки и состояние, ничего не меняя")

    sub.add_parser("check-gigachat", help="проверить ключ GigaChat, TLS и доступность модели")

    p_boot = sub.add_parser("bootstrap", help="обработать всю историю чата через GigaChat и создать state.json")
    p_boot.add_argument("--from", dest="date_from", default=None, help="начало периода ISO 8601 (по умолчанию 2026-12-17)")
    p_boot.add_argument("--force", action="store_true", help="перезаписать существующий runtime.json")
    p_boot.add_argument("--no-deploy", action="store_true", help="не загружать state.json на Beget")

    p_run = sub.add_parser("run", help="живой режим: слушать MAX и обновлять карту")
    p_run.add_argument("--once", action="store_true", help="один цикл проверки и выхода")
    p_run.add_argument("--debounce", action="store_true", help="в режиме --once подождать debounce перед обработкой")
    p_run.add_argument("--no-deploy", action="store_true", help="не загружать state.json на Beget")

    p_pub = sub.add_parser("publish", help="пересобрать web/state.json из runtime.json и загрузить его")
    p_pub.add_argument("--no-deploy", action="store_true", help="только записать локально, без Beget")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
    )
    # Сторонние библиотеки не должны засорять вывод.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    settings = load_settings()
    try:
        catalog = Catalog(settings.data_dir)
    except Exception as exc:
        print(f"Ошибка загрузки каталога: {exc}", file=sys.stderr)
        return 1

    try:
        if args.command == "status":
            info = _status(settings, catalog)
            _print_status(info)
            return 0

        if args.command == "check-gigachat":
            result = check_gigachat(settings, catalog)
            _print_json(result)
            return 0

        if args.command == "bootstrap":
            summary = bootstrap(
                settings,
                catalog,
                date_from=args.date_from,
                force=args.force,
                deploy=not args.no_deploy,
            )
            _print_json(summary)
            return 0

        if args.command == "publish":
            summary = publish(settings, catalog, deploy=not args.no_deploy)
            _print_json(summary)
            return 0

        if args.command == "run":
            if args.once:
                summary = asyncio.run(
                    run_once(settings, catalog, deploy=not args.no_deploy, debounce=args.debounce)
                )
                _print_json(summary)
            else:
                asyncio.run(run_forever(settings, catalog, deploy=not args.no_deploy))
            return 0

        parser.error("неизвестная команда")
        return 2
    except KeyboardInterrupt:
        print("\nОстановлено пользователем.", file=sys.stderr)
        return 130
    except (PipelineError, StateError, ExtractionError, MaxMcpError, DeployError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # неожиданные ошибки — безtraceback в обычном режиме
        if args.verbose:
            raise
        print(f"Непредвиденная ошибка ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
