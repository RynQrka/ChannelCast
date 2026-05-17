FROM python:3.12-slim-bookworm

WORKDIR /app

COPY --from=builder /app/.venv /app/.venv

COPY . .

RUN groupadd -r channelcast && useradd -r -g channelcast -s /sbin/nologin channelcast && \
    mkdir -p data sessions db && \
    chown -R channelcast:channelcast data sessions db

ENV DB_PATH=data/channelcast.db \
    TMP_DIR=/tmp/channelcast \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app

USER channelcast

CMD ["/app/.venv/bin/python", "main.py"]