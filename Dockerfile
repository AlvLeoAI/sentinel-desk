FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    PORT=8080 \
    SENTINEL_ROLE=api \
    SENTINEL_DB_PATH=/tmp/sentinel_desk/ledger.sqlite3

WORKDIR /app

RUN pip install --no-cache-dir uv==0.11.7 \
    && useradd --create-home --uid 10001 sentinel \
    && mkdir -p /app /tmp/sentinel_desk \
    && chown -R sentinel:sentinel /app /tmp/sentinel_desk

COPY --chown=sentinel:sentinel pyproject.toml uv.lock README.md ./
COPY --chown=sentinel:sentinel .streamlit ./.streamlit
COPY --chown=sentinel:sentinel src ./src
COPY --chown=sentinel:sentinel ui ./ui
COPY --chown=sentinel:sentinel scripts/entrypoint.sh ./scripts/entrypoint.sh

RUN chmod +x ./scripts/entrypoint.sh

USER sentinel

RUN uv sync --locked --no-dev --no-cache

EXPOSE 8080

ENTRYPOINT ["./scripts/entrypoint.sh"]
