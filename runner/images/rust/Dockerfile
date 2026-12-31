# ForgeRun Rust Sandbox Runner Image
# Build from repository root: docker build -f runner/images/rust/Dockerfile -t forgerun-runner-rust:dev .
# Must be launched hardened: --network none --read-only --cap-drop ALL --security-opt no-new-privileges --pids-limit 64 --user 10001:10001
FROM rust:1.90-slim-bookworm@sha256:64232e656c058f4468e8d024e990acff04f0fd5a5c0a88a574dc37773d7325c9

RUN apt-get update && \
    DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends && \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends python3 python3-venv && \
    python3 -m venv /opt/forgerun-venv && \
    /opt/forgerun-venv/bin/pip install --no-cache-dir pydantic==2.14.4 && \
    /opt/forgerun-venv/bin/pip uninstall -y setuptools && \
    rm -f /usr/share/python-wheels/setuptools-*.whl && \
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
    printf '#!/bin/sh\nexec /opt/forgerun-venv/bin/python3 /opt/forgerun/runner/entrypoint.py "$@"\n' > /usr/local/bin/forgerun-runner && \
    chmod 755 /opt/forgerun/runner/entrypoint.py /usr/local/bin/forgerun-runner

RUN rm -rf /usr/bin/chfn /usr/bin/chsh /usr/bin/passwd && \
    ln -sf /usr/local/rustup/toolchains/*/bin/rustc /usr/local/bin/rustc && \
    find / -xdev \( -perm -4000 -o -perm -2000 \) -type f -exec chmod a-s {} + || true

WORKDIR /workspace
USER 10001:10001

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    FORGERUN_DISABLE_UNSHARE=1 \
    PATH="/usr/local/bin:/usr/bin:/bin"

ENTRYPOINT ["/usr/local/bin/forgerun-runner"]
