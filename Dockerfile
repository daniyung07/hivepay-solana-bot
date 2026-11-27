FROM python:3.12-slim

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    gnupg \
    && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN cd /app/baileys_worker && npm ci --omit=dev && cd /app && mkdir -p /data /data/wa_session /data/sessions

ENV PYTHONUNBUFFERED=1 \
    ENABLE_SELENIUM_ENGINE=false \
    BOT_DATA_DIR=/data \
    WA_SESSION_DIR=/data/wa_session \
    SESSIONS_DIR=/data/sessions \
    PORT=8080

EXPOSE 8080

VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD sh -c "curl -fsS http://localhost:${PORT:-8080}/health || exit 1"

CMD ["python", "start_cloud.py"]
