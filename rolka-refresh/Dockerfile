FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PYTHONIOENCODING=utf-8 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl nodejs npm && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY package.json ./package.json
RUN npm install --omit=dev --no-audit --no-fund

COPY app ./app
COPY data ./data
COPY deploy.mjs ./deploy.mjs
COPY certs ./certs

RUN mkdir -p /app/bin /app/certs /app/public

ENV MAX_STATE_DIR=/tmp/max-mcp-server/rolka-orchestrator \
    MAX_PROFILE=rolka-orchestrator \
    MAX_READ_ONLY=true \
    MAX_APPEAR_ONLINE=false \
    ROLKA_MAX_STATE_DIR=/tmp/max-mcp-server/rolka-orchestrator \
    ROLKA_SLUG=koster-492fa59a86026af1 \
    ROLKA_PUBLIC_BASE_URL=http://recept-app.bhpi.ru

EXPOSE 10000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "10000"]
