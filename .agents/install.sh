#!/usr/bin/env bash
set -euo pipefail

# Strip non-interactive early-return guard from ~/.bashrc so non-interactive
# shells pick up persisted PATH/environment exports.
sed -i '/case \$- in/,/esac/d' ~/.bashrc 2>/dev/null || true

# Build the pinned pcb-agent Docker image and fetch the checksum-verified
# Freerouting jar into tools/ via `make setup`.
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  # If the host has custom local CA certificates (e.g., cloud sandbox proxy),
  # layer them into a temporary base image so curl/uv inside `docker build`
  # trust them without modifying the tracked Dockerfile.
  if [ -d /usr/local/share/ca-certificates ] && compgen -G "/usr/local/share/ca-certificates/*.crt" >/dev/null; then
    KICAD_BASE="$(sed -n 's/^KICAD_BASE := //p' Makefile)"
    TMP_CTX="$(mktemp -d)"
    trap 'rm -rf "$TMP_CTX"' EXIT
    cp /usr/local/share/ca-certificates/*.crt "$TMP_CTX/"
    cat > "$TMP_CTX/Dockerfile" <<EOF
FROM ${KICAD_BASE}
USER root
COPY *.crt /usr/local/share/ca-certificates/
RUN update-ca-certificates
ENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
ENV REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt
ENV CURL_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt
ENV UV_SYSTEM_CERTS=true
USER kicad
EOF
    docker build -q -t pcb-agent-kicad-base:10.0 "$TMP_CTX"
    make setup KICAD_BASE=pcb-agent-kicad-base:10.0
  else
    make setup
  fi
else
  # Fallback when Docker is unavailable: still fetch the pinned Freerouting jar.
  FREEROUTING_VERSION="$(sed -n 's/^export FREEROUTING_VERSION := //p' Makefile)"
  FREEROUTING_SHA256="$(sed -n 's/^export FREEROUTING_SHA256  := //p' Makefile)"
  FREEROUTING_VERSION="$FREEROUTING_VERSION" FREEROUTING_SHA256="$FREEROUTING_SHA256" \
    bash scripts/fetch-freerouting.sh tools
fi
