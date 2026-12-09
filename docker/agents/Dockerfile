FROM python:3.12-slim-trixie

WORKDIR /app

# gcc builds wheels that have no binary for this platform (e.g. psutil on arm64).
RUN apt-get update && apt-get install -y gcc python3-dev \
    && rm -rf /var/lib/apt/lists/*

# The runner needs the API package (fastmcp, the in-process MCP server), and
# Celery autodiscovery imports every task module, which needs the worker deps.
COPY requirements ./requirements/
COPY setup.py ./
RUN mkdir src
RUN pip install --no-cache-dir --require-hashes --no-deps -r requirements/lock/build.txt && \
    pip install --no-cache-dir --require-hashes --no-deps --no-build-isolation --only-binary :all: --no-binary ebooklib -r requirements/lock/agents.txt && \
    pip install --no-cache-dir --no-index --no-build-isolation -e ".[api,workers]" && \
    pip check

COPY src/ ./src/
RUN pip install --no-cache-dir --no-index --no-build-isolation -e ".[api,workers]"

RUN apt-get purge -y gcc python3-dev && apt-get autoremove -y

RUN mkdir -p /app/memory_files
# Code stays root-owned: kb reads it and writes only its files.
RUN chmod -R a+rX /app && useradd -m -u 1000 kb && chown -R kb:kb /app/memory_files

USER kb

ENV PYTHONPATH="/app"
# External MCP servers must never reach the stack's own container networks.
ENV MCP_BLOCK_CONTAINER_NETWORKS=1
ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}
