FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    PORT=8080 \
    SENTINEL_ROLE=api \
    SENTINEL_DB_PATH=/tmp/sentinel_desk/ledger.sqlite3

WORKDIR /app

RUN pip install --no-cache-dir uv==0.11.7 \
    && useradd --create-home --uid 10001 sentinel

COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY ui ./ui
COPY scripts/entrypoint.sh ./scripts/entrypoint.sh

RUN uv sync --locked --no-dev \
    && chmod +x ./scripts/entrypoint.sh \
    && mkdir -p /tmp/sentinel_desk \
    && chown -R sentinel:sentinel /app /tmp/sentinel_desk

USER sentinel

EXPOSE 8080

ENTRYPOINT ["./scripts/entrypoint.sh"]
