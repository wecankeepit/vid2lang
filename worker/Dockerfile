FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY worker/requirements-cloud.txt /app/worker/
RUN pip install --no-cache-dir --require-hashes -r /app/worker/requirements-cloud.txt

# The worker itself, with none of its dependencies resolved again, and built with the pinned,
# hashed build backend (requirements-build.txt) instead of whatever pip would fetch into its
# isolated build. The backend is removed again in the same layer: it is not part of what runs.
COPY worker/requirements-build.txt /app/worker/
COPY worker/pyproject.toml worker/README.md /app/worker/
COPY worker/src /app/worker/src
RUN pip install --no-cache-dir --require-hashes -r /app/worker/requirements-build.txt \
    && pip install --no-cache-dir --no-deps --no-build-isolation /app/worker \
    && pip uninstall -y hatchling packaging pathspec pluggy tomlkit trove-classifiers

# The emitted JSON Schemas the worker validates against (render.SCHEMA_DIR).
COPY packages/shared/schema /app/packages/shared/schema

# Not root. Cloud Run runs whatever user the image says.
RUN useradd --create-home --uid 10001 worker
USER worker
ENV HOME=/home/worker

ENV PYTHONUNBUFFERED=1 \
    VID2LANG_RUNNER=cloud \
    VID2LANG_STORAGE=cloud \
    VID2LANG_CONCURRENCY=1

# One execution takes what is aimed at it and exits when nothing is left, so the job costs
# nothing while idle (`--once`). Same entrypoint the machine uses, with the cloud identity.
ENTRYPOINT ["vid2lang-worker"]
CMD ["--runner", "cloud", "run", "--once"]
