# ForgeRun Web Workbench (React/Vite -> unprivileged non-root Nginx on port 8080)
# Build from apps/web context (avoids root .dockerignore excluding apps/web/):
#   docker build -f apps/web/Dockerfile -t forgerun-web:<tag> apps/web

FROM node:22-alpine@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400 AS builder

WORKDIR /build

COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY index.html tsconfig.json vite.config.ts ./
COPY src ./src

ARG VITE_API_BASE_URL=""
ENV VITE_API_BASE_URL=${VITE_API_BASE_URL}

RUN npm run build

FROM nginxinc/nginx-unprivileged:1.29-alpine-slim@sha256:59678856b05324b7f6371f26eb1520be7fcd8bdc8ab380fc4913db8503e5a842 AS runtime

USER root

RUN apk upgrade --no-cache && \
    addgroup -g 10001 -S forgerun && \
    adduser -u 10001 -S -G forgerun -H -s /sbin/nologin forgerun && \
    mkdir -p /var/cache/nginx /var/run /tmp /usr/share/nginx/html && \
    chown -R 10001:10001 /var/cache/nginx /var/run /tmp /usr/share/nginx/html && \
    chmod 1777 /tmp

COPY nginx.conf /etc/nginx/nginx.conf
COPY --from=builder --chown=10001:10001 /build/dist /usr/share/nginx/html

# Optional runtime override for API_UPSTREAM and NGINX_RESOLVER without mutating read-only /etc/nginx.
# Strictly validate and rewrite via awk ENVIRON (prevents newline, sed, and backslash-escape injection).
RUN printf '%s\n' \
    '#!/bin/sh' \
    'set -eu' \
    'CONFIG="/etc/nginx/nginx.conf"' \
    'if [ -n "${API_UPSTREAM:-}" ] || [ -n "${NGINX_RESOLVER:-}" ]; then' \
    '  CONFIG="/tmp/nginx.conf"' \
    '  cp /etc/nginx/nginx.conf "$CONFIG"' \
    '  if [ -n "${API_UPSTREAM:-}" ]; then' \
    '    awk '\''BEGIN { v = ENVIRON["API_UPSTREAM"]; exit !(v ~ /^https?:\/\/[A-Za-z0-9._-]+(:[0-9]{1,5})?$/ && index(v, "\n") == 0 && index(v, "\r") == 0) }'\'' || { echo "Invalid API_UPSTREAM" >&2; exit 2; }' \
    '    awk '\''/^[[:space:]]*set \$api_upstream / { print "        set $api_upstream " ENVIRON["API_UPSTREAM"] ";"; next } { print }'\'' "$CONFIG" > "${CONFIG}.tmp" && mv "${CONFIG}.tmp" "$CONFIG"' \
    '  fi' \
    '  if [ -n "${NGINX_RESOLVER:-}" ]; then' \
    '    awk '\''BEGIN { v = ENVIRON["NGINX_RESOLVER"]; exit !(v ~ /^[A-Za-z0-9.:-]+( [A-Za-z0-9.:-]+)*$/ && index(v, "\n") == 0 && index(v, "\r") == 0) }'\'' || { echo "Invalid NGINX_RESOLVER" >&2; exit 2; }' \
    '    awk '\''/^[[:space:]]*resolver / { print "    resolver " ENVIRON["NGINX_RESOLVER"] " valid=30s ipv6=off;"; next } { print }'\'' "$CONFIG" > "${CONFIG}.tmp" && mv "${CONFIG}.tmp" "$CONFIG"' \
    '  fi' \
    'fi' \
    'exec nginx -c "$CONFIG" -g "daemon off;"' \
    > /usr/local/bin/forgerun-web-entrypoint.sh && \
    chmod 755 /usr/local/bin/forgerun-web-entrypoint.sh

# Strip leftover setuid/setgid bits (defense-in-depth).
RUN find / -xdev \( -perm -4000 -o -perm -2000 \) -type f -exec chmod a-s {} + || true

USER 10001:10001
EXPOSE 8080

ENTRYPOINT ["/usr/local/bin/forgerun-web-entrypoint.sh"]
