# syntax=docker/dockerfile:1
#
# BoxMedia — multi-stage build to a distroless, non-root, read-only runtime.
# All base images pinned by digest (never a mutable tag). The final image has no
# shell, package manager, or build tools, and carries no secrets in any layer.

# --- Stage 1: compile Tailwind CSS (keeps Node out of the final image) ---
# The image is built and published for linux/amd64 only. The Tailwind binary is pinned by
# its release and its checksum.
FROM debian:bookworm-slim@sha256:abd67ffcfa541b485a3dff59865ab629aa048a6c613e639d36e7456b0b229241 AS assets
ARG TAILWIND_VERSION=v3.4.17
ARG TAILWIND_SHA256=7d24f7fa191d2193b78cd5f5a42a6093e14409521908529f42d80b11fde1f1d4
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /build
RUN curl -fsSL -o tailwindcss \
      "https://github.com/tailwindlabs/tailwindcss/releases/download/${TAILWIND_VERSION}/tailwindcss-linux-x64" \
 && echo "${TAILWIND_SHA256}  tailwindcss" | sha256sum -c - \
 && chmod +x tailwindcss
COPY tailwind.config.js ./
COPY styles ./styles
COPY app/templates ./app/templates
# Templates must be present before this runs — Tailwind tree-shakes unused classes.
RUN ./tailwindcss -c tailwind.config.js -i styles/tailwind.css -o /assets/app.css --minify

# --- Stage 2: install Python dependencies (hash-pinned) into a target dir ---
FROM python:3.13-slim-trixie@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f AS builder
WORKDIR /build
COPY requirements-runtime.txt ./
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --require-hashes --no-deps --target=/install -r requirements-runtime.txt

# --- Stage 3: distroless runtime ---
FROM gcr.io/distroless/python3-debian13:nonroot@sha256:ea9e345788506e3b546f48ac256f461ab4c98bd08360878ae27fb1ec500304f0 AS runtime
# OCI labels: the source label is what links the GHCR package to the repo.
LABEL org.opencontainers.image.source="https://github.com/aiulian25/boxmedia" \
      org.opencontainers.image.description="Weekly box-office hits, matched against your Radarr library for one-click adding" \
      org.opencontainers.image.licenses="MIT"
# The distroless base points SSL_CERT_FILE at its own Debian bundle, and httpx prefers that
# over certifi. Without the last line the image ignores the hash-pinned bundle and trusts
# whatever the base last shipped — when this was written, PYSEC-2026-4320's compromised root.
ENV PYTHONPATH=/app/deps:/app \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SSL_CERT_FILE=/app/deps/certifi/cacert.pem \
    TMPDIR=/data/.tmp
WORKDIR /app
COPY --from=builder /install /app/deps
COPY app /app/app
COPY --from=assets /assets/app.css /app/app/static/css/app.css

# Non-root numeric UID (distroless "nonroot" = 65532); read-only rootfs at runtime.
USER 65532:65532
EXPOSE 8686

# No shell/curl exists — the healthcheck is a plain Python one-liner.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["/usr/bin/python3", "-c", \
       "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8686/health').status==200 else 1)"]

ENTRYPOINT ["/usr/bin/python3", "-m", "uvicorn", "app.main:create_app", \
            "--factory", "--host", "0.0.0.0", "--port", "8686", "--proxy-headers", \
            "--ws", "none"]
