FROM python:3.12-slim-trixie

WORKDIR /app

COPY requirements ./requirements/
COPY setup.py ./
RUN mkdir src
RUN pip install --require-hashes --no-deps -r requirements/lock/build.txt && \
    pip install --require-hashes --no-deps --no-build-isolation --only-binary :all: --no-binary ebooklib -r requirements/lock/migrations.txt && \
    pip install --no-index --no-build-isolation -e ".[common]" && \
    pip check

COPY src/ ./src/
RUN pip install --no-index --no-build-isolation -e ".[common]"

RUN mkdir -p /app/memory_files
ENV PYTHONPATH="/app"

# Run the migrations (as root - this is a one-shot container)
CMD ["alembic", "-c", "/app/db/migrations/alembic.ini", "upgrade", "head"] 