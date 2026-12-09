FROM python:3.12-slim-trixie

WORKDIR /app

RUN apt-get update && apt-get install -y \
    libpq-dev gcc pandoc git openssh-client \
    texlive-xetex texlive-fonts-recommended texlive-plain-generic \
    texlive-lang-greek texlive-lang-cyrillic texlive-lang-european \
    texlive-luatex texlive-latex-extra texlive-latex-recommended \
    texlive-science texlive-fonts-extra \
    fontconfig \
    # For optional LibreOffice support (uncomment if needed)
    # libreoffice-writer \
    && apt-get purge -y gcc && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

COPY requirements ./requirements/
COPY setup.py ./
RUN mkdir src
RUN pip install --require-hashes --no-deps -r requirements/lock/build.txt && \
    pip install --require-hashes --no-deps --no-build-isolation --only-binary :all: --no-binary ebooklib -r requirements/lock/workers.txt && \
    pip install --no-index --no-build-isolation -e ".[workers]" && \
    pip check && \
    python -c 'import jwt; assert "RS256" in jwt.algorithms.get_default_algorithms()'

# Install Python dependencies
COPY src/ ./src/
RUN pip install --no-index --no-build-isolation -e ".[workers]"

# Copy entrypoint scripts and set permissions
COPY docker/workers/entry.sh ./entry.sh
RUN chmod +x entry.sh

RUN mkdir -p /app/memory_files

COPY docker/workers/unnest-table.lua ./unnest-table.lua

# Create user and set permissions
RUN useradd -m -u 1000 kb
RUN mkdir -p /var/cache/fontconfig /home/kb/.cache/fontconfig && \
    chown -R kb:kb /var/cache/fontconfig /home/kb/.cache/fontconfig /app

USER kb

# Git config will be set via environment variables
ENV GIT_USER_EMAIL=${GIT_USER_EMAIL:-me@some.domain}
ENV GIT_USER_NAME=${GIT_USER_NAME:-memory}
RUN git config --global user.email "${GIT_USER_EMAIL}" && \
    git config --global user.name "${GIT_USER_NAME}"

# Default queues to process. Must stay aligned with the route map in
# src/memory/common/celery_app.py:task_routes — every queue name a task
# routes to (via SLACK_ROOT, FORUMS_ROOT, etc.) needs to appear here OR
# in the docker-compose override or the task pile up in Redis with no
# consumer. The default is the superset; out-of-the-box `docker run`
# should consume every queue the codebase publishes to.
ENV QUEUES="backfill,backup,blogs,calendar,comic,custom,discord,ebooks,email,forums,github,google,maintenance,meetings,notes,people,photos,reports,scheduler,slack,slack-sync,verification"
ENV PYTHONPATH="/app"
# External MCP servers must never reach the stack's own container networks.
ENV MCP_BLOCK_CONTAINER_NETWORKS=1
ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}

ENTRYPOINT ["./entry.sh"] 