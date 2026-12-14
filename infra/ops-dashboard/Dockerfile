FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends sqlite3 openssh-client curl \
    && rm -rf /var/lib/apt/lists/*

COPY --from=litestream/litestream:0.3 /usr/local/bin/litestream /usr/local/bin/litestream

WORKDIR /app
COPY infra/ops-dashboard/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY infra/ops-dashboard/app.py ./ops_app.py
COPY infra/failover/ ./failover/
COPY infra/litestream/ ./litestream/
RUN chmod +x ./failover/scripts/*.sh ./litestream/*.sh

EXPOSE 8700
HEALTHCHECK --interval=30s --timeout=4s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8700/healthz', timeout=3)" || exit 1

CMD ["uvicorn", "ops_app:app", "--host", "0.0.0.0", "--port", "8700", "--proxy-headers", "--forwarded-allow-ips=*"]
