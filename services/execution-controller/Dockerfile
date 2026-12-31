# ForgeRun Execution Controller (defaults to Kubernetes Job backend; never runs user code in production)
# Build from repository root: docker build -f services/execution-controller/Dockerfile -t forgerun-execution-controller:<tag> .
# Note: requires root .dockerignore to allow services/, packages/contracts/python/, and runner/.

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

RUN pip install --no-cache-dir \
    "aiokafka==0.15.0" \
    "httpx==0.29.0" \
    "sqlalchemy[asyncio]==2.1.10" \
    "asyncpg==0.32.0" \
    "psycopg2-binary==2.9.13" \
    "pydantic==2.14.4" \
    "pydantic-settings==2.16.4"

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS runtime

COPY --from=builder /opt/venv /opt/venv

RUN groupadd -g 10001 forgerun && \
    useradd -u 10001 -g forgerun -m -s /sbin/nologin forgerun && \
    mkdir -p /app /tmp && \
    chown 10001:10001 /tmp && \
    chmod 1777 /tmp

WORKDIR /app

COPY --chown=10001:10001 packages/contracts/python /app/packages/contracts/python
COPY --chown=10001:10001 services/api/src /app/services/api/src
COPY --chown=10001:10001 services/outbox-publisher/telemetry.py /app/services/outbox-publisher/telemetry.py
COPY --chown=10001:10001 services/result-collector/collector.py /app/services/result-collector/collector.py
COPY --chown=10001:10001 services/execution-controller/adapters.py /app/services/execution-controller/adapters.py
COPY --chown=10001:10001 services/execution-controller/controller.py /app/services/execution-controller/controller.py
COPY --chown=10001:10001 services/execution-controller/reconciler.py /app/services/execution-controller/reconciler.py
COPY --chown=10001:10001 runner/core /app/runner/core
COPY --chown=10001:10001 runner/adapters /app/runner/adapters
COPY --chown=10001:10001 runner/dispatcher.py /app/runner/dispatcher.py

# Strip extraneous account tools and leftover setuid/setgid bits (defense-in-depth).
RUN rm -rf /var/lib/apt/lists/* /root/.cache /usr/bin/chfn /usr/bin/chsh /usr/bin/passwd && \
    find / -xdev \( -perm -4000 -o -perm -2000 \) -type f -exec chmod a-s {} + || true

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    EXECUTION_BACKEND="kubernetes" \
    CONTROLLER_METRICS_ADDR="0.0.0.0:9102" \
    PATH="/opt/venv/bin:/usr/local/bin:/usr/bin:/bin" \
    PYTHONPATH="/app:/app/packages/contracts/python"

USER 10001:10001
EXPOSE 9102

CMD ["python", "services/execution-controller/controller.py"]
