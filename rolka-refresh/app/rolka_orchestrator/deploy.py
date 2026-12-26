"""Загрузка state.json на Beget через Node-скрипт tools/deploy/deploy.mjs (FTPS)."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from typing import Any

from .config import Settings

log = logging.getLogger(__name__)


class DeployError(RuntimeError):
    pass


def deploy_state(settings: Settings, *, timeout: int = 120) -> dict[str, Any]:
    script = settings.root / "tools" / "deploy" / "deploy.mjs"
    if not script.exists():
        raise DeployError(f"Не найден скрипт деплоя: {script}")
    node = shutil.which("node")
    if not node:
        raise DeployError("Node.js не найден в PATH — нужен для FTPS-загрузки state.json")
    if not settings.beget_host or not settings.beget_user or not settings.beget_password:
        raise DeployError("Не заданы BEGET_FTP_HOST / BEGET_FTP_USER / BEGET_FTP_PASSWORD в .env")
    if not settings.slug:
        raise DeployError("Не задан секретный слаг (data/slug.txt)")

    env = dict(os.environ)
    env.update(
        {
            "BEGET_FTP_HOST": settings.beget_host,
            "BEGET_FTP_USER": settings.beget_user,
            "BEGET_FTP_PASSWORD": settings.beget_password,
            "ROLKA_SLUG": settings.slug,
        }
    )
    cmd = [node, str(script), "--state"]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(settings.root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DeployError(f"Не удалось запустить деплой: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-600:]
        raise DeployError(f"FTPS-загрузка state.json не удалась: {detail}")
    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    for line in reversed(lines):
        try:
            data = json.loads(line)
            if isinstance(data, dict) and data.get("remoteDir"):
                return data
        except json.JSONDecodeError:
            continue
    raise DeployError(f"Деплой завершился без отчёта: {(proc.stdout or '')[:300]}")
