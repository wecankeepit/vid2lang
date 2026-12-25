# The vid2lang worker as the CLOUD runner (docs/MULTI-USER.md §3.4): the same deterministic code
# the Mac mini runs, packaged for Cloud Run, taking only tasks aimed at `cloud` and asking its
# model only through the user's own OpenRouter connection.
#
# Build from the REPOSITORY ROOT, not from worker/ (the schema the worker validates against lives
# in packages/shared):
#
#     docker build -f worker/Dockerfile -t vid2lang-worker-cloud .
#
# What is deliberately NOT here:
#   * no model of any kind (the owner's rule: only deterministic logic runs here, and a model
#     is asked over the user's own key) -- the image has ffmpeg and yt-dlp, and that is all;
#   * no service-account key file: Cloud Run attaches the job's own service account and the
#     worker uses it through application default credentials;
#   * no secrets file, no GEMINI_API_KEY / TWELVELABS_API_KEY, and
#     `--runner cloud` drops them even if a deploy sets one by mistake (config.load);
#   * no VID2LANG_MACHINE_ID: a cloud instance is nobody's machine, and config.load refuses
#     the two together.
#
# Extras (in the export): `firestore` (the queue, the bucket, the key envelope) and `transcript`
# (yt-dlp). Not `gemini`, `twelvelabs`, `thumbnails` or `pdf`: no cloud task type uses them.
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Dependencies first, so a code change does not reinstall them, and **from the lock**: this file
# is `uv export` of worker/uv.lock (the command is its first line), every line hashed, so the
# image runs the same versions the Mac mini does instead of whatever PyPI has that day. Refresh
# it with that command whenever uv.lock changes (a test fails when they disagree).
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
