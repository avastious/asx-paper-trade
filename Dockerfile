# ASX 24/7 paper market: oracle + market (bots, perps, paper demo flow) + public gateway in
# one container. Paper money only. Guide: deploy/README.md.
#
#   docker build -t asx-perps .
#   docker run -d --name asx-perps --restart unless-stopped --stop-timeout 40 \
#       -p 80:8080 -v asx-data:/app/data asx-perps
#
# State (Yahoo history cache, data/live, data/market) lives in the /app/data volume and
# survives restarts and image updates. The first boot downloads the missing history (free
# Yahoo, throttled, a few minutes) before the oracle starts.

# --- build: install the locked dependencies into /app/.venv with uv -----------------------
FROM python:3.12-slim-bookworm AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.15 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-install-project

# --- run ----------------------------------------------------------------------------------
FROM python:3.12-slim-bookworm
RUN groupadd --system --gid 10001 asx && useradd --system --uid 10001 --gid asx --home /app --shell /usr/sbin/nologin asx
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY --chown=asx:asx config ./config
COPY --chown=asx:asx session ./session
COPY --chown=asx:asx fairvalue ./fairvalue
COPY --chown=asx:asx ingest ./ingest
COPY --chown=asx:asx oracle ./oracle
COPY --chown=asx:asx bots ./bots
COPY --chown=asx:asx engine ./engine
COPY --chown=asx:asx backtest ./backtest
RUN mkdir -p /app/data && chown asx:asx /app/data
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MPLBACKEND=Agg \
    MPLCONFIGDIR=/tmp/matplotlib \
    XDG_CACHE_HOME=/app/data/.cache \
    ASX_HTTP_HOST=0.0.0.0 \
    PORT=8080 \
    ASX_PUBLIC_MODE=1 \
    ASX_BOOTSTRAP_CACHE=1
USER asx
VOLUME ["/app/data"]
EXPOSE 8080
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=60s --timeout=10s --start-period=15m --retries=3 \
    CMD python -c "import os,sys,urllib.request as u; p=os.environ.get('ASX_HTTP_PORT') or os.environ.get('PORT','8080'); sys.exit(0 if u.urlopen(f'http://127.0.0.1:{p}/health', timeout=8).status == 200 else 1)"
CMD ["python", "-m", "engine.launch"]
