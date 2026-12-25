# The forced aligner, as a Cloud Run job.
#
# Built on the slim Python image with ffmpeg from apt, because the audio is whatever the
# transcription ask uploaded and ffmpeg is already what produced it. The model is COPIED IN, not downloaded at boot:
# a boot-time fetch turns every cold start into a network call and makes the job depend on
# Hugging Face being up.
#
# On torch: ALIGNER.md recommends onnxruntime over PyTorch for image size, and that is still the
# right end state. This first image uses the CPU torch wheel because `ctc`-style alignment needs
# the model's logits and the Apache checkpoint ships in transformers format -- an ONNX export is
# a separate, provable step, and doing it in the same change as the first deploy would mean two
# unproven things at once. The `--index-url` below pins the CPU wheel, which is ~200 MB rather
# than the ~2.5 GB CUDA default. Nothing here needs a GPU.
FROM python:3.12-slim AS base

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu \
      --extra-index-url https://pypi.org/simple -r requirements.txt

# The model, fetched at BUILD time into the image.
ARG MODEL_ID=facebook/wav2vec2-base-960h
ENV ALIGNER_MODEL_DIR=/models/wav2vec2-base-960h
RUN python -c "\
from transformers import AutoModelForCTC, AutoTokenizer; \
import os; d = os.environ['ALIGNER_MODEL_DIR']; m = '${MODEL_ID}'; \
AutoModelForCTC.from_pretrained(m).save_pretrained(d); \
AutoTokenizer.from_pretrained(m).save_pretrained(d)"

COPY src/ /app/src/
ENV PYTHONPATH=/app/src

# Meta's Apache-2.0 NOTICE travels with anything built from its weights (Apache-2.0 §4). Not
# needed for wav2vec2-base-960h, which is Facebook's own Apache release with no NOTICE file, but
# the step stays so that swapping MODEL_ID does not silently drop an attribution requirement.
COPY NOTICE /app/NOTICE

ENTRYPOINT ["python", "-m", "aligner.job"]
