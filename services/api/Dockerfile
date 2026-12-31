# ForgeRun Control-Plane API (FastAPI + Uvicorn)
# Build from repository root: docker build -f services/api/Dockerfile -t forgerun-api:<tag> .
# Note: requires root .dockerignore to allow services/, packages/contracts/python/, and problems/catalog/.

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

RUN pip install --no-cache-dir \
    "fastapi==0.168.5" \
    "uvicorn[standard]==0.58.0" \
    "sqlalchemy[asyncio]==2.1.10" \
    "asyncpg==0.32.0" \
    "psycopg2-binary==2.9.13" \
    "alembic==1.20.1" \
    "redis==8.2.1" \
    "python-jose[cryptography]==3.5.0" \
    "passlib[bcrypt]==1.9.6" \
    "bcrypt==5.1.0" \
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
COPY --chown=10001:10001 services/api/migrations /app/services/api/migrations
COPY --chown=10001:10001 services/api/alembic.ini /app/services/api/alembic.ini
COPY --chown=10001:10001 problems/catalog /app/problems/catalog

# Strip extraneous account tools and leftover setuid/setgid bits (defense-in-depth).
RUN rm -rf /var/lib/apt/lists/* /root/.cache /usr/bin/chfn /usr/bin/chsh /usr/bin/passwd && \
    find / -xdev \( -perm -4000 -o -perm -2000 \) -type f -exec chmod a-s {} + || true

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:/usr/local/bin:/usr/bin:/bin" \
    PYTHONPATH="/app:/app/packages/contracts/python"

USER 10001:10001
EXPOSE 8000

CMD ["uvicorn", "services.api.src.main:app", "--host", "0.0.0.0", "--port", "8000"]
