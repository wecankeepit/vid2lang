"""Tests built from the model that actually shipped, not from this package's assumptions.

**Why this file exists.** `words.py` was written for Meta omniASR's SentencePiece tokenizer and
grouped words by a leading `▁`. The model that shipped is `wav2vec2-base-960h`, whose
vocabulary is 32 symbols -- uppercase letters, an apostrophe, and `|` -- and which never emits
`▁` at all. Every existing test passed anyway, because each one built its own `pieces` list
containing `▁`: the fixtures asserted this package's assumption rather than any real
tokenizer's output. The first live execution produced **one unit for a 69-word transcript**.

So the vocabulary below is the real one, copied from
`huggingface.co/facebook/wav2vec2-base-960h/raw/main/vocab.json`.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from aligner.engine import (
    MAX_UNKNOWN_FRACTION,
    fit_to_vocabulary,
    frame_rate_of,
    refuse_unrepresentable,
)
from aligner.words import WORD_DELIMITER, word_groups

#: The shipped model's convolution strides, copied from
#: `huggingface.co/facebook/wav2vec2-base-960h/raw/main/config.json` -- the same source as the
#: vocabulary below, and for the same reason: an assumption written into a fixture proves
#: nothing about the model that actually runs.
REAL_CONV_STRIDE = (5, 2, 2, 2, 2, 2, 2)

#: The shipped model's entire alphabet, in its own order.
REAL_VOCAB = {
    symbol: index
    for index, symbol in enumerate(
        ["<pad>", "<s>", "</s>", "<unk>", "|", "E", "T", "A", "O", "N", "I", "H", "S", "R",
         "D", "L", "U", "M", "W", "C", "F", "G", "Y", "P", "B", "V", "K", "'", "X", "J",
         "Q", "Z"]
    )
}


def _tokenize(text: str) -> list[str]:
    """What a CTC character tokenizer does: one symbol per character, space as the delimiter."""
    return [WORD_DELIMITER if char == " " else char for char in text]


# === the bug the live execution found ======================================================


def test_a_character_tokenization_yields_one_unit_per_word() -> None:
    """The regression. Under the old `▁` grouping this returned ONE group for the lot."""
    groups = word_groups(_tokenize("WHAT DOES AI MEAN"))
    assert len(groups) == 4, f"four words, got {len(groups)} group(s)"


def test_a_sixty_nine_word_transcript_does_not_collapse_to_one_unit() -> None:
    """The exact shape of the live failure, at the live size."""
    words = ["WORD"] * 69
    assert len(word_groups(_tokenize(" ".join(words)))) == 69


def test_the_delimiter_belongs_to_no_word() -> None:
    """Its frames are the gap between words, so neither side may claim them -- a word whose span

    included the following silence would report an end later than it was spoken.
    """
    pieces = _tokenize("AB CD")
    groups = word_groups(pieces)
    assert groups == [[0, 1], [3, 4]], groups
    assert pieces[2] == WORD_DELIMITER


def test_a_single_word_is_one_unit_under_either_convention() -> None:
    """The one ambiguous case, and it is the harmless one: no delimiter appears, so the

    SentencePiece path runs, and for a single word both conventions agree.
    """
    assert len(word_groups(_tokenize("HELLO"))) == 1


def test_the_sentencepiece_convention_still_works() -> None:
    """The control. Nothing about the fix may break the tokenizer this package was written for."""
    assert len(word_groups(["▁what", "▁does", "▁ai"])) == 3


# === the text never reaching the model =====================================================


def test_a_lowercase_transcript_is_raised_to_the_models_alphabet() -> None:
    """Our Whisper transcripts are lowercase; this vocabulary is uppercase and the tokenizer's

    `do_lower_case: false` means "do not change the input", not "case does not matter". Every
    letter mapped to `<unk>`, and the alignment returned times and a score anyway.
    """
    assert fit_to_vocabulary("what does ai mean", REAL_VOCAB) == "WHAT DOES AI MEAN"


def test_punctuation_the_alphabet_lacks_becomes_a_word_boundary() -> None:
    """A 32-symbol alphabet has no comma or full stop. Dropping them outright would weld two

    words together; replacing them with a space keeps the boundary.
    """
    assert fit_to_vocabulary("hello, world. ok", REAL_VOCAB) == "HELLO WORLD OK"


def test_an_apostrophe_survives_because_the_alphabet_has_one() -> None:
    assert fit_to_vocabulary("that's", REAL_VOCAB) == "THAT'S"


def test_a_lowercase_vocabulary_is_not_forced_to_uppercase() -> None:
    """Derived from the vocabulary, not hard-coded, because the per-language models this grows

    into will not all be uppercase -- and a hard-coded `.upper()` would break the first
    lowercase one in exactly the same silent way.
    """
    lower = {symbol: i for i, symbol in enumerate(["<pad>", "<unk>", "|", *"abcdefghijklmnop"])}
    assert fit_to_vocabulary("ABC def", lower) == "abc def"


def test_a_mixed_case_vocabulary_is_left_alone() -> None:
    """Neither rule applies, so the text passes through: guessing would be worse than not."""
    mixed = {symbol: i for i, symbol in enumerate(["<pad>", "<unk>", "|", "A", "b", "C"])}
    assert fit_to_vocabulary("AbC", mixed) == "AbC"


def test_the_unknown_threshold_is_a_fraction_not_a_count() -> None:
    """A long transcript may legitimately carry a few symbols the alphabet lacks; a short one

    made entirely of them is not alignable. A count would conflate the two.
    """
    assert 0.0 < MAX_UNKNOWN_FRACTION < 1.0


def test_punctuation_between_letters_does_not_weld_two_words() -> None:
    """The case the first version of this test missed.

    "hello, world" has a space after the comma, so dropping the comma outright still leaves the
    boundary and the test passed either way -- a mutation replacing the space with "" survived.
    Punctuation with no space around it is where welding actually happens.
    """
    assert fit_to_vocabulary("hello,world", REAL_VOCAB) == "HELLO WORLD"
    assert fit_to_vocabulary("one.two.three", REAL_VOCAB) == "ONE TWO THREE"


# === text the model cannot represent =======================================================


def test_text_outside_the_alphabet_is_refused_rather_than_aligned() -> None:
    """The live failure's root cause, as an assertion.

    A lowercase transcript against this uppercase vocabulary became a run of `<unk>`, and the
    alignment returned times and a score regardless. The score was then the SAME for a true and
    a degraded transcript -- it was measuring the unknowns, not the speech.
    """
    import pytest

    all_unknown = ["<unk>"] * 20
    with pytest.raises(ValueError, match="not in the model's vocabulary"):
        refuse_unrepresentable(all_unknown, "<unk>")


def test_a_few_unknowns_are_tolerated() -> None:
    """A digit or an unusual symbol in a long transcript is ordinary and must not refuse it."""
    pieces = ["A"] * 99 + ["<unk>"]
    refuse_unrepresentable(pieces, "<unk>")  # must not raise


def test_an_empty_tokenization_is_not_a_division_by_zero() -> None:
    refuse_unrepresentable([], "<unk>")


def test_a_transcript_half_outside_the_alphabet_is_refused() -> None:
    """The threshold has to bite well before 100%.

    The first version of this only tested 20/20 unknown, so a mutation loosening the threshold
    to 0.99 survived -- and a transcript that is half unrepresentable aligns to nothing useful
    just as surely as one that is wholly so.
    """
    import pytest

    half = ["A", "<unk>"] * 10
    with pytest.raises(ValueError, match="10/20"):
        refuse_unrepresentable(half, "<unk>")


def test_a_fifth_outside_the_alphabet_is_refused() -> None:
    """Where the line actually sits: 20% is too much to be a stray symbol."""
    import pytest

    with pytest.raises(ValueError):
        refuse_unrepresentable(["A"] * 16 + ["<unk>"] * 4, "<unk>")


def test_the_tokenizer_is_not_built_without_its_word_delimiter() -> None:
    """Structural, and the limitation is worth stating: `transformers` is not installed in the

    test environment, so the tokenizer cannot be constructed here and this cannot be a
    behavioural test without adding a heavy dependency to CI.

    It is kept anyway because `word_delimiter_token=None` is a mistake that has already reached
    production once. It removed the only word boundary a CTC character model has, collapsed a
    69-word transcript into one unit, and made the paraphrase check inert -- silently, with the
    job exiting 0 and reporting an alignment. A string match is weak evidence, but it is the
    only evidence available for this line, and the regression it guards is not hypothetical.
    """
    from pathlib import Path

    engine = (Path(__file__).resolve().parents[1] / "src" / "aligner" / "engine.py").read_text()
    construction = engine[engine.index("AutoTokenizer.from_pretrained(") :]
    construction = construction[: construction.index(")") + 1]
    assert "word_delimiter_token" not in construction, construction


# === the frame rate comes from the model, and refuses to be guessed ==========================


def test_the_shipped_models_real_stride_implies_fifty_hertz() -> None:
    """Every live timestamp so far assumes 50 Hz. This checks that against the published

    config's strides rather than against the number 50 written somewhere in this package.
    """
    assert frame_rate_of(SimpleNamespace(conv_stride=REAL_CONV_STRIDE)) == 50.0


def test_a_config_declaring_no_stride_is_refused_rather_than_assumed() -> None:
    """The hole that mattered. This used to default to wav2vec2's own stride for any model that

    did not declare one, so a swapped-in model with a different stride would have produced
    plausible captions with **every timestamp scaled by a constant factor** -- drift a reviewer
    would blame on the alignment rather than on the frame rate. Nothing would have failed.
    """
    with pytest.raises(ValueError, match="no conv_stride"):
        frame_rate_of(SimpleNamespace())
    with pytest.raises(ValueError, match="no conv_stride"):
        frame_rate_of(SimpleNamespace(conv_stride=()))


def test_a_stride_implying_an_absurd_rate_is_refused() -> None:
    """A misread config is far likelier than a genuinely exotic encoder, so an implausible rate

    is treated as the former.
    """
    with pytest.raises(ValueError, match="outside the 10-200"):
        frame_rate_of(SimpleNamespace(conv_stride=(2,)))  # 8000 Hz
    with pytest.raises(ValueError, match="outside the 10-200"):
        frame_rate_of(SimpleNamespace(conv_stride=(320, 16)))  # 3.1 Hz


def test_a_different_stride_gives_a_different_rate() -> None:
    """The point of deriving it: a model striding 640 samples runs at 25 Hz, and every

    timestamp must follow.
    """
    assert frame_rate_of(SimpleNamespace(conv_stride=(5, 2, 2, 2, 2, 2, 2, 2))) == 25.0
