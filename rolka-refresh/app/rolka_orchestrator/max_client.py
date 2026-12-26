"""Минимальный MCP-клиент к локальному max-mcp-server (только чтение).

Запускает отдельный процесс max-mcp-server с собственным state-dir, чтобы не
конфликтовать с профилем `default`, который использует OpenCode. Сессия MAX
копируется туда скриптом scripts/setup-max-profile.ps1.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from .config import Settings

log = logging.getLogger(__name__)


class MaxMcpError(RuntimeError):
    pass


class MaxMcpClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None
        self._errlog = None

    def _params(self) -> StdioServerParameters:
        env = dict(os.environ)
        env["MAX_STATE_DIR"] = str(self.settings.max_state_dir)
        env["MAX_PROFILE"] = self.settings.max_profile
        env["MAX_READ_ONLY"] = "true"
        env["MAX_APPEAR_ONLINE"] = "false"
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        script = self.settings.max_mcp_script
        if os.name == "nt":
            if not script.exists():
                raise MaxMcpError(f"Не найден лаунчер MAX MCP: {script}")
            command = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
            args = [
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
                "serve",
                "--transport",
                "stdio",
                "--read-only",
            ]
        else:
            command = os.environ.get("PYTHON", sys.executable)
            args = ["-m", "max_mcp_server", "serve", "--transport", "stdio", "--read-only"]
        return StdioServerParameters(command=command, args=args, env=env, cwd=str(self.settings.root))

    async def connect(self) -> None:
        if self._session is not None:
            return
        self.settings.max_state_dir.mkdir(parents=True, exist_ok=True)
        log_dir = self.settings.root / "orchestrator" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        self._errlog = open(log_dir / "max-mcp.log", "a", encoding="utf-8", buffering=1)
        stack = AsyncExitStack()
        try:
            read_stream, write_stream = await stack.enter_async_context(
                stdio_client(self._params(), errlog=self._errlog)
            )
            session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
            await session.initialize()
            self._stack = stack
            self._session = session

            # MCP-сервер первым сообщает initialize, но PyMAX-адаптер может ещё
            # быть в reconnect/startup. Дождёмся готовности перед вызовом инструментов.
            import asyncio
            await asyncio.sleep(3.0)

            log.info("MAX MCP подключён (профиль %s)", self.settings.max_profile)
        except BaseException:
            await stack.aclose()
            if self._errlog is not None:
                self._errlog.close()
                self._errlog = None
            raise

    async def close(self) -> None:
        stack, self._stack = self._stack, None
        self._session = None
        if stack is not None:
            try:
                await stack.aclose()
            except BaseException as exc:  # anyio иногда бросает ExceptionGroup при закрытии
                log.debug("Закрытие MAX MCP: %s", type(exc).__name__)
        if self._errlog is not None:
            try:
                self._errlog.close()
            except OSError:
                pass
            self._errlog = None

    async def __aenter__(self) -> "MaxMcpClient":
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if self._session is None:
            raise MaxMcpError("MAX MCP не подключён")
        try:
            result = await self._session.call_tool(name, arguments, read_timeout_seconds=120.0)
        except Exception as exc:
            raise MaxMcpError(f"Ошибка вызова {name}: {type(exc).__name__}: {str(exc)[:300]}") from exc

        texts: list[str] = []
        for item in getattr(result, "content", None) or []:
            text = getattr(item, "text", None)
            if text is not None:
                texts.append(text)
        payload = "\n".join(texts).strip()
        if getattr(result, "is_error", False):
            raise MaxMcpError(payload or f"{name}: инструмент вернул ошибку")
        if not payload:
            structured = getattr(result, "structured_content", None)
            if structured is not None:
                return structured
            raise MaxMcpError(f"{name}: пустой ответ инструмента")
        try:
            return json.loads(payload)
        except json.JSONDecodeError as exc:
            raise MaxMcpError(f"{name}: ответ не является JSON: {payload[:200]}") from exc

    async def read_messages(
        self,
        chat_id: int,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 500,
        order: str = "asc",
        max_pages: int = 10,
    ) -> list[dict[str, Any]]:
        """Прочитать текстовые и сервисные сообщения через max_read_messages (read-only)."""
        collected: list[dict[str, Any]] = []
        seen: set[int] = set()
        cursor: str | None = None
        for _ in range(max_pages):
            arguments: dict[str, Any] = {
                "chat_id": int(chat_id),
                "limit": int(limit),
                "order": order,
                "format": "full",
            }
            if date_from:
                arguments["date_from"] = date_from
            if date_to:
                arguments["date_to"] = date_to
            if cursor:
                arguments["cursor"] = cursor
            last_read_error = None
            for attempt in range(6):
                try:
                    data = await self.call_tool("max_read_messages", arguments)
                    break
                except MaxMcpError as exc:
                    last_read_error = exc
                    text = str(exc).lower()
                    if any(word in text for word in ("not_logged_in", "upstream_error", "переподключ", "нет соединения")):
                        if attempt < 5:
                            import asyncio
                            await asyncio.sleep(15.0)
                            continue
                    raise
            else:
                raise last_read_error or MaxMcpError("max_read_messages: retry exhausted")
            if not isinstance(data, dict):
                raise MaxMcpError("max_read_messages: неожиданный формат ответа")
            if data.get("error"):
                raise MaxMcpError(str(data.get("error")))
            messages = data.get("messages") or []
            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                try:
                    mid = int(msg.get("id"))
                except (TypeError, ValueError):
                    continue
                if mid in seen:
                    continue
                seen.add(mid)
                collected.append(msg)
            next_cursor = data.get("next_cursor")
            if not data.get("has_more") or not next_cursor or next_cursor == cursor:
                break
            cursor = str(next_cursor)
        return collected
