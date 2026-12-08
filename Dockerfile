# Fubon agent app image (linux/amd64).
#
# fubon_neo is installed from PyPI as `fubon-neo` (published since 2026-11-12;
# Fubon requires SDK >= 2.5.0 before 2026/12/31). The manylinux x86_64 wheel
# (cp37-abi3, works on Python 3.8-3.13) is pulled by pip -- no wheel is staged
# into the build context any more. Version floor lives in requirements.txt.
FROM --platform=linux/amd64 python:3.12-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    python3-dev \
    build-essential \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt \
    && python -c "import importlib.metadata as m; from fubon_neo.sdk import FubonSDK; v=m.version('fubon-neo'); print('fubon-neo', v, FubonSDK); assert tuple(int(x) for x in v.split('.')[:3]) >= (2, 5, 0), 'need fubon-neo >= 2.5.0'"

COPY . .
RUN pip install --no-cache-dir /app/

ENV FUBON_AGENT_CONF=/app/config/agent_settings.yaml
ENV PORT=8080
ENV PYTHONUNBUFFERED=1

# workers=1: single process = single Fubon session.
# timeout aligns with Cloud Run --timeout 600; concurrency=50 holds long requests.
CMD gunicorn --workers 1 \
    --worker-class uvicorn.workers.UvicornWorker \
    --bind 0.0.0.0:${PORT} \
    --timeout 600 \
    --keep-alive 5 \
    main:app
