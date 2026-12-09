# Backend base stage
FROM python:3.12-slim-trixie AS backend-base

WORKDIR /app

# Install build dependencies and runtime tools
RUN apt-get update && apt-get install -y \
    gcc \
    g++ \
    python3-dev \
    curl \
    openssh-client \
    && rm -rf /var/lib/apt/lists/*

# Copy and install Python requirements
COPY requirements ./requirements/
RUN mkdir src
COPY setup.py ./
# Do an initial install to get the dependencies cached
RUN pip install --require-hashes --no-deps -r requirements/lock/build.txt && \
    pip install --require-hashes --no-deps --no-build-isolation --only-binary :all: --no-binary ebooklib -r requirements/lock/api.txt && \
    pip install --no-index --no-build-isolation -e ".[api]" && \
    pip check

# Frontend build stage
FROM node:22-alpine AS frontend-builder

WORKDIR /frontend
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./

# Set Vite environment variables for build from build args
ARG SESSION_COOKIE_NAME
ENV VITE_SESSION_COOKIE_NAME=${SESSION_COOKIE_NAME}

RUN npm run build

# Final stage
FROM backend-base

# Install the package with Python source code
COPY src/ ./src/
RUN pip install --no-index --no-build-isolation -e ".[api]"

# Remove build dependencies to reduce image size
RUN apt-get purge -y gcc g++ python3-dev && \
    apt-get autoremove -y && \
    rm -rf /var/lib/apt/lists/*

# Copy frontend build output from frontend stage
COPY --from=frontend-builder /frontend/dist ./static/
# Migration scripts let /health report the code's expected alembic head
COPY db/migrations ./db/migrations
# install.sh creates the first admin with it through `docker compose exec api`
COPY tools/add_user.py ./tools/add_user.py

# Create directories for app
RUN mkdir -p /app/memory_files
ENV PYTHONPATH="/app"
# External MCP servers must never reach the stack's own container networks.
ENV MCP_BLOCK_CONTAINER_NETWORKS=1

# Code and static assets stay root-owned: kb reads them and writes only where it must.
RUN chmod -R a+rX /app && useradd -m kb
RUN mkdir -p /var/cache/fontconfig /home/kb/.cache/fontconfig && \
    chown -R kb:kb /var/cache/fontconfig /home/kb/.cache/fontconfig /app/memory_files

USER kb

# Set environment variables
ENV PORT=8000
# FORWARDED_ALLOW_IPS controls which IPs Uvicorn trusts to set X-Forwarded-*
# headers (and thus rewrite scope["client"] from XFF before request handling).
# Default to loopback only: an attacker setting XFF over a direct connection
# is no longer trusted, which is what the rate limiter relies on. Operators
# running behind a real reverse proxy must set this to the proxy's IP(s) and
# mirror the same set in RATE_LIMIT_TRUSTED_PROXIES.
ENV FORWARDED_ALLOW_IPS="127.0.0.1,::1"
EXPOSE 8000

ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}

CMD python -m memory.common.settings api && exec uvicorn memory.api.app:app --host 0.0.0.0 --port 8000 --timeout-graceful-shutdown 10 --proxy-headers --forwarded-allow-ips "$FORWARDED_ALLOW_IPS"
