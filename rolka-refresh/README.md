# Rolka Map Refresh on Render

Этот сервис предоставляет HTTP endpoint для ручного обновления карты ролевой.

## Public endpoints

- `GET /health` — состояние сервиса;
- `POST /api/refresh` с заголовком `X-Rolka-Key` — обновляет state через MAX и GigaChat и загружает `state.json` на Beget.

## Required Render secret environment variables

- `GIGACHAT_CREDENTIALS` — ключ GigaChat;
- `BEGET_FTP_HOST`;
- `BEGET_FTP_USER`;
- `BEGET_FTP_PASSWORD`;
- `MAX_SESSION_JSON_BASE64` — base64 содержимого `session.json` рабочего профиля MAX;
- `ROLKA_REFRESH_KEY` — секретный ключ для кнопки обновления.

## Rules

- MAX MCP starts with `MAX_READ_ONLY=true`;
- no message text or MAX user ID is written to public state;
- Beget receives only `state.json` in the secret subfolder;
- runtime state stays outside the repository;
- failed GigaChat/MAX operations do not overwrite existing `state.json`.
