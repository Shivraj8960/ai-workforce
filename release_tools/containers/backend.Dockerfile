FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    NEX_DATABASE_PATH=/var/lib/nex-ai/workforce.db
WORKDIR /app/backend
COPY backend/requirements.lock /tmp/requirements.lock
RUN python -m pip install --no-cache-dir --only-binary=:all: --require-hashes -r /tmp/requirements.lock \
 && python -c "import sqlite3; sqlite3.connect(':memory:').execute('SELECT unixepoch()')" \
 && groupadd --gid 10001 nexai \
 && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin nexai \
 && mkdir -p /var/lib/nex-ai && chown 10001:10001 /var/lib/nex-ai
COPY backend/ /app/backend/
USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-proxy-headers"]
