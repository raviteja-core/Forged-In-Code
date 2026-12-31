# ForgeRun Python Sandbox Runner Image
# Build from repository root: docker build -f runner/images/python/Dockerfile -t forgerun-runner-python:dev .
# Must be launched hardened: --network none --read-only --cap-drop ALL --security-opt no-new-privileges --pids-limit 32 --user 10001:10001
FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2

# Install pinned Pydantic runtime for the trusted runner entrypoint.
RUN pip install --no-cache-dir pydantic==2.14.4

# Create non-root execution user and directories (aligned with deploy/policies/runner-job-template.yaml).
RUN groupadd -g 10001 runner && \
    useradd -u 10001 -g runner -m -s /sbin/nologin runner && \
    mkdir -p /workspace /tmp /run/forgerun /opt/forgerun/packages/contracts/python && \
    chown -R runner:runner /workspace /tmp && \
    chmod 700 /workspace /tmp && \
    chmod 755 /run/forgerun

# Copy trusted runner package and minimal contract enums only (no config/settings/API/DB/Kafka libs).
COPY runner /opt/forgerun/runner
COPY packages/contracts/python/forgerun_contracts/enums.py /opt/forgerun/packages/contracts/python/forgerun_contracts/enums.py
RUN printf 'from forgerun_contracts.enums import FailureType, Language, Verdict\n__all__ = ["FailureType", "Language", "Verdict"]\n' > /opt/forgerun/packages/contracts/python/forgerun_contracts/__init__.py && \
    chmod 755 /opt/forgerun/runner/entrypoint.py && \
    ln -sf /opt/forgerun/runner/entrypoint.py /usr/local/bin/forgerun-runner

# Remove extraneous tools and strip leftover setuid/setgid bits (defense-in-depth).
RUN rm -rf /var/lib/apt/lists/* /root/.cache /usr/bin/chfn /usr/bin/chsh /usr/bin/passwd && \
    find / -xdev \( -perm -4000 -o -perm -2000 \) -type f -exec chmod a-s {} + || true

WORKDIR /workspace
USER 10001:10001

# Container/gVisor supplies namespace, network, seccomp, and PID isolation.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    FORGERUN_DISABLE_UNSHARE=1 \
    PATH="/usr/local/bin:/usr/bin:/bin"

ENTRYPOINT ["/usr/local/bin/forgerun-runner"]
