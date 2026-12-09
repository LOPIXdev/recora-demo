FROM python:3.12-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 RECORA_DEMO_DATA_DIR=/var/lib/recora
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 recora \
    && useradd --uid 10001 --gid 10001 --no-create-home recora \
    && install -d -o recora -g recora -m 0700 /var/lib/recora
WORKDIR /srv/recora
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY app/ app/
USER 10001:10001
EXPOSE 8000
# Probes /ready on the configured port. It sends the proxy secret from the environment when one is set.
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s \
    CMD ["python", "-c", "import os, urllib.request as u; s = os.environ.get('RECORA_DEMO_PROXY_SECRET'); u.urlopen(u.Request('http://127.0.0.1:%s/ready' % os.environ.get('PORT', '8000'), headers={'X-Recora-Proxy-Secret': s} if s else {}), timeout=3).close()"]
# Hosts such as Render assign PORT; 8000 otherwise. exec keeps Uvicorn as PID 1 for signal handling.
CMD ["sh", "-c", "exec python -m uvicorn app.demo:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --no-access-log --no-proxy-headers --limit-concurrency 32 --timeout-keep-alive 5 --timeout-graceful-shutdown 120 --http h11"]
