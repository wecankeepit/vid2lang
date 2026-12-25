"""The acoustic model seam — the only part of this service a test cannot settle.

Everything else here takes an emission matrix or a token span and is provable against synthetic
inputs. This file is where real weights load, so it is deliberately thin: fetch audio, produce
emissions chunk by chunk, hand them to `align.forced_align`, group them with `words.units`.

**The model is a per-language Apache-2.0 wav2vec2 CTC checkpoint in `transformers` format** --
see ALIGNER.md §1a-2 for why not Meta's omniASR weights (they are a fairseq2 `.pt` with no
`config.json`, which `AutoModelForCTC` cannot load) and why not the MMS default (CC-BY-NC).
`ALIGNER_MODEL_DIR` points at a directory baked into the image.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any

import numpy as np

from .align import forced_align
from .chunking import chunk_spans, covers_exactly
from .coverage import Coverage, decode_greedy
from .coverage import measure as coverage_of
from .words import Unit, units

log = logging.getLogger("aligner.engine")

SAMPLE_RATE = 16_000

#: Above this share of `<unk>`, the text is not in the model's alphabet and no alignment of it
#: means anything. A few unknowns are ordinary -- a digit, an unusual symbol.
MAX_UNKNOWN_FRACTION = 0.10


def refuse_unrepresentable(pieces: list[str], unk_token: str) -> None:
    """Raise when too much of the text is outside the model's alphabet.

    A separate function because it is the one assertion that most needed a test and was least
    reachable: inside `align` it sits behind a model load, so nothing could drive it. The first
    version was never exercised at all and a mutation disabling it survived every test.
    """
    if not pieces:
        return
    unknown = sum(1 for piece in pieces if piece == unk_token)
    if unknown / len(pieces) > MAX_UNKNOWN_FRACTION:
        raise ValueError(
            f"{unknown}/{len(pieces)} symbols are not in the model's vocabulary; "
            f"the text cannot be aligned by this model"
        )


def fit_to_vocabulary(text: str, vocab: dict[str, int]) -> str:
    """Put the text in the alphabet the model was actually trained on.

    A CTC character model's vocabulary is its alphabet, and `wav2vec2-base-960h`'s is uppercase.
    Nothing in the tokenizer will do this: `do_lower_case: false` means "do not change the case
    of the input", not "this model is case-insensitive".

    Derived from the vocabulary rather than hard-coded, because the per-language models this is
    meant to grow into will not all be uppercase, and a hard-coded `.upper()` would break the
    first lowercase one in exactly the same silent way.
    """
    letters = [symbol for symbol in vocab if len(symbol) == 1 and symbol.isalpha()]
    if letters and all(symbol.isupper() for symbol in letters):
        text = text.upper()
    elif letters and all(symbol.islower() for symbol in letters):
        text = text.lower()
    #: Drop what the alphabet has no symbol for, keeping word boundaries. Punctuation is the
    #: common case: a Whisper transcript has commas and full stops, and a 32-symbol alphabet
    #: has neither.
    kept = [
        symbol if (symbol in vocab or symbol == " ") else " "
        for symbol in text
    ]
    return " ".join("".join(kept).split())
MODEL_DIR_ENV = "ALIGNER_MODEL_DIR"


@dataclass(frozen=True)
class Alignment:
    units: list[Unit]
    script: str | None
    #: How much of the audio's speech these units account for. A separate fact from the score,
    #: never folded into it: the score says the words given were really said, coverage says
    #: whether that was all of what was said.
    coverage: Coverage | None = None


class Engine:
    """Loads once, aligns many. A job execution handles every part of one video."""

    def __init__(self, model_dir: str) -> None:
        from transformers import AutoModelForCTC, AutoTokenizer

        log.info("loading the alignment model from %s", model_dir)
        self.model = AutoModelForCTC.from_pretrained(model_dir).eval()
        #: **The delimiter is kept.** It used to be disabled here with
        #: `word_delimiter_token=None`, which removed the only word boundary a CTC character
        #: model has -- `|`. Without it every word ran into the next and the whole transcript
        #: became one unit, which made the paraphrase check inert.
        self.tokenizer = AutoTokenizer.from_pretrained(model_dir)
        self.blank_id = int(getattr(self.model.config, "pad_token_id", 0) or 0)
        self.frames_per_second = frame_rate_of(self.model.config)

    def emissions(self, waveform: np.ndarray) -> np.ndarray:
        """Log-probabilities for the whole part, chunked past the model's ~40 s ceiling.

        Chunks of **emissions**, not of alignment: the pieces are concatenated along the time
        axis and aligned once, so no window boundary ever falls inside a word. See
        `chunking.py`.
        """
        import torch

        duration = len(waveform) / SAMPLE_RATE
        chunks = chunk_spans(duration)
        if not covers_exactly(chunks, duration):
            #: A gap here does not raise on its own -- it silently drops whatever words fell in
            #: it, and the alignment that follows looks entirely normal.
            raise AssertionError(f"chunks do not tile {duration}s: {chunks}")

        pieces: list[np.ndarray] = []
        for chunk in chunks:
            audio = waveform[int(chunk.start * SAMPLE_RATE) : int(chunk.end * SAMPLE_RATE)]
            with torch.inference_mode():
                logits = self.model(torch.from_numpy(audio).unsqueeze(0).float()).logits[0]
                frames = torch.log_softmax(logits, dim=-1).numpy()
            first = round(chunk.keep_offset * self.frames_per_second)
            last = first + round(chunk.keep_seconds * self.frames_per_second)
            pieces.append(frames[first:last])
        return np.concatenate(pieces, axis=0)

    def align(
        self,
        audio_uri: str,
        text: str,
        language: str,
        offset_seconds: float = 0.0,
    ) -> Alignment:
        from .gcs import read_audio

        waveform = read_audio(audio_uri, SAMPLE_RATE)
        fitted = fit_to_vocabulary(text, self.tokenizer.get_vocab())
        token_ids = self.tokenizer(fitted, add_special_tokens=False)["input_ids"]
        pieces = self.tokenizer.convert_ids_to_tokens(token_ids)
        #: **Refuse text the model cannot represent, rather than aligning it anyway.**
        #: `wav2vec2-base-960h` has a 32-symbol UPPERCASE vocabulary and `do_lower_case: false`,
        #: so a lowercase transcript -- which is what our Whisper transcripts are -- mapped every
        #: letter to `<unk>`. The alignment still returned times and a score, and the score was
        #: the same for a true transcript and for a deliberately degraded one (-28.01 against
        #: -26.87, the degraded one marginally BETTER), because both were the same run of
        #: unknowns. A low score read as "alignment is hard"; it meant "the text never reached
        #: the model". That must be an error, not a verdict.
        refuse_unrepresentable(pieces, self.tokenizer.unk_token)
        #: One forward pass, used for both the alignment and the coverage. Coverage therefore
        #: cannot drift away from the alignment the way a separate VAD could.
        log_probs = self.emissions(waveform)
        spans = forced_align(log_probs, list(token_ids), self.blank_id)
        script = language.split("_")[-1] if "_" in language else None
        return Alignment(
            units=units(spans, pieces, script, self.frames_per_second, offset_seconds),
            script=script,
            #: Against the model's own greedy decode of the same forward pass, not against
            #: gaps in the alignment -- a missing word leaves no gap, which is what sank the
            #: first design. See `coverage.py`.
            coverage=coverage_of(
                decode_greedy(log_probs, self.blank_id, self.tokenizer.convert_ids_to_tokens),
                fitted.split(),
                self.frames_per_second,
            ),
        )


def frame_rate_of(config: Any) -> float:
    """Frames per second of the encoder output, from the model's own convolution strides.

    wav2vec2 strides 320 samples, so 50 Hz at 16 kHz. **Every timestamp the aligner produces is
    a frame index divided by this number**, so a wrong value does not fail -- it silently
    scales the whole transcript, and a reviewer comparing captions against the video sees drift
    rather than an error.

    A `frames_per_second` asserted to match what the config implies would be comparing the
    value to its own source: it is computed from the config, so such a check cannot fail. The
    hole worth closing is the **fallback**. This used to read
    `getattr(config, "conv_stride", (320,))`, which quietly assumed wav2vec2's stride for any
    model that did not declare one -- so swapping in a model with a different stride, or one
    whose config names the field differently, would have produced plausible-looking captions
    with every time wrong by a constant factor. Now it refuses.
    """
    strides = getattr(config, "conv_stride", None)
    if not strides:
        raise ValueError(
            f"{type(config).__name__} declares no conv_stride, so the frame rate cannot be "
            f"derived; every timestamp would be scaled by a guess"
        )
    total = float(np.prod(strides))
    if total <= 0:
        raise ValueError(f"conv_stride {strides!r} is not a usable stride")
    rate = SAMPLE_RATE / total
    #: A plausibility bound, not a model whitelist. CTC speech encoders land between about
    #: 10 and 200 Hz; anything outside that says the config was misread rather than that an
    #: unusual model is in use.
    if not 10.0 <= rate <= 200.0:
        raise ValueError(
            f"conv_stride {strides!r} implies {rate:.1f} frames/second, which is outside the "
            f"10-200 Hz a CTC speech encoder should produce"
        )
    log.info("frame rate %.1f Hz, from conv_stride %s", rate, list(strides))
    return rate


def load_engine() -> Engine:
    model_dir = os.environ.get(MODEL_DIR_ENV)
    if not model_dir:
        raise RuntimeError(f"{MODEL_DIR_ENV} is not set")
    return Engine(model_dir)
