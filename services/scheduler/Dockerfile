# ForgeRun Custom Rust Scheduler
# Build from repository root: docker build -f services/scheduler/Dockerfile -t forgerun-scheduler:<tag> .
# Note: requires root .dockerignore to allow services/scheduler/, packages/contracts/rust/, Cargo.toml, and Cargo.lock.

FROM rust:1.90-bookworm@sha256:3914072ca0c3b8aad871db9169a651ccfce30cf58303e5d6f2db16d1d8a7e58f AS builder

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        cmake \
        pkg-config \
        libsasl2-dev \
        libssl-dev \
        zlib1g-dev && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /src

COPY Cargo.toml Cargo.lock ./
COPY packages/contracts/rust ./packages/contracts/rust
COPY services/scheduler ./services/scheduler

RUN cargo build --release --locked --bin forgerun-scheduler

FROM debian:bookworm-slim@sha256:8fc23199a66929a35c183c2592c022cd5a99f07fd512fc0e1b9cee4b7329fe2c AS runtime

RUN apt-get update && \
    DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends && \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates \
        libsasl2-2 \
        libssl3 \
        zlib1g && \
    rm -rf /var/lib/apt/lists/*

RUN groupadd -g 10001 forgerun && \
    useradd -u 10001 -g forgerun -m -s /sbin/nologin forgerun && \
    mkdir -p /tmp && \
    chown 10001:10001 /tmp && \
    chmod 1777 /tmp

COPY --from=builder /src/target/release/forgerun-scheduler /usr/local/bin/forgerun-scheduler
RUN chmod 755 /usr/local/bin/forgerun-scheduler

# Strip extraneous account tools and leftover setuid/setgid bits (defense-in-depth).
RUN rm -rf /var/lib/apt/lists/* /root/.cache /usr/bin/chfn /usr/bin/chsh /usr/bin/passwd && \
    find / -xdev \( -perm -4000 -o -perm -2000 \) -type f -exec chmod a-s {} + || true

ENV SCHEDULER_METRICS_ADDR="0.0.0.0:9100"

USER 10001:10001
EXPOSE 9100

ENTRYPOINT ["/usr/local/bin/forgerun-scheduler"]
