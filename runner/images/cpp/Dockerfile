# ForgeRun C++ Sandbox Runner Image (minimal Debian slim + g++ without buildpack-deps/ImageMagick bloat)
# Build from repository root: docker build -f runner/images/cpp/Dockerfile -t forgerun-runner-cpp:dev .
# Must be launched hardened: --network none --read-only --cap-drop ALL --security-opt no-new-privileges --pids-limit 64 --user 10001:10001
FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2

RUN apt-get update && \
    DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends && \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends g++ && \
    pip install --no-cache-dir pydantic==2.14.4 && \
    rm -rf /var/lib/apt/lists/* /root/.cache

RUN groupadd -g 10001 runner && \
    useradd -u 10001 -g runner -m -s /sbin/nologin runner && \
    mkdir -p /workspace /tmp /run/forgerun /opt/forgerun/packages/contracts/python && \
    chown -R runner:runner /workspace /tmp && \
    chmod 700 /workspace /tmp && \
    chmod 755 /run/forgerun

COPY runner /opt/forgerun/runner
COPY packages/contracts/python/forgerun_contracts/enums.py /opt/forgerun/packages/contracts/python/forgerun_contracts/enums.py
RUN printf 'from forgerun_contracts.enums import FailureType, Language, Verdict\n__all__ = ["FailureType", "Language", "Verdict"]\n' > /opt/forgerun/packages/contracts/python/forgerun_contracts/__init__.py && \
    chmod 755 /opt/forgerun/runner/entrypoint.py && \
    ln -sf /opt/forgerun/runner/entrypoint.py /usr/local/bin/forgerun-runner

RUN rm -rf /usr/bin/chfn /usr/bin/chsh /usr/bin/passwd && \
    find / -xdev \( -perm -4000 -o -perm -2000 \) -type f -exec chmod a-s {} + || true

WORKDIR /workspace
USER 10001:10001

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    FORGERUN_DISABLE_UNSHARE=1 \
    PATH="/usr/local/bin:/usr/bin:/bin"

ENTRYPOINT ["/usr/local/bin/forgerun-runner"]
