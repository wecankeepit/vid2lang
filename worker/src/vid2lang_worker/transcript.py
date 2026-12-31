"""The shared transcript floor.

Engine-independent by design: whichever arm produced the analysis, the primary transcript
is the same one, so a disagreement between arms is a disagreement about the video and not
about the words. Caption tracks come from yt-dlp; an audio-only download is transcribed by the
audio route (`audio_transcript.py`, asked of bloomwinnow) when there is no manual track that
survives being checked.

Order: a *validated* manual caption track, then the audio transcript, then YouTube's automatic
captions. Manual captions come first only when they pass — see `validation.py` for what "pass"
means and why a manual track cannot simply be trusted. The audio transcript comes ahead of the
automatic track because it is the better transcription of the same audio, not merely the last
resort.

**No model runs on this machine.** There is no local transcriber and no fallback to one: the
audio is asked of a subscription seat (a capped paid call last), and a failure there is a typed
failure. A test fails if any worker module imports a local inference library.
"""

from __future__ import annotations

import json
import re
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .log import get
from .validation import (
    Check,
    DroppedSegment,
    Validation,
    check_whisper,
    validate_manual,
)

log = get("transcript")

#: Mirrors DEFAULT_WHISPER_MAX_MINUTES in packages/shared/src/types/transcript.ts.
DEFAULT_WHISPER_MAX_MINUTES = 120

# Matches the TranscriptSource enum in packages/shared; kept in step through the JSON Schema.
SOURCES = (
    "youtube_manual",
    "youtube_auto",
    "whisper_large_v3",
    "whisper_medium",
    "whisper_small",
    "whisper_base",
    "whisper_tiny",
    "gemini_nonverbatim",
    "none_no_speech",
    # Made by asking bloomwinnow's audio route (a subscription seat, last a capped paid call).
    # Which seat or model answered each part is on `Transcript.transcription`, not in the name.
    "bloomwinnow_audio",
    # Written only by the visitors' lane in functions/src/library; never by this worker.
    "gemini_transcribed",
)

#: Preferred caption languages, in order. English first because that is what this archive is
#: for. Deliberately exact codes rather than a wildcard: `en.*` also matches YouTube's
#: machine-translated tracks (`en-de`, `en-fr`, …), which are translations of a transcript
#: rather than a transcript, and asking for all of them is what gets the caption endpoint to
#: answer 429.
LANGUAGE_PREFERENCE = ("en", "en-orig", "en-US", "en-GB")

#: A caption track this short for a video of any length is a placeholder, not a transcript.
MIN_USABLE_CHARACTERS = 20


def media_url(video_id: str, url: str | None = None) -> str:
    """What to hand yt-dlp for this video.

    A YouTube watch URL is a pure function of the id, so most callers pass nothing. Anything
    else — a Facebook reel, say — carries its own URL on the video document, because the id
    alone does not determine it.
    """
    return url or f"https://www.youtube.com/watch?v={video_id}"


def has_caption_tracks(url: str) -> bool:
    """Whether this platform serves caption tracks worth asking for.

    Facebook serves none at all, so probing costs a network round trip to learn nothing and
    the answer is always straight to Whisper. Asked as a question about the URL rather than
    a flag on the call, so a new platform gets the right behaviour by default.
    """
    return "youtube.com" in url or "youtu.be" in url


@dataclass
class Segment:
    start_seconds: float
    text: str
    end_seconds: float | None = None
    speaker: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "start_seconds": round(self.start_seconds, 3),
            "end_seconds": round(self.end_seconds, 3) if self.end_seconds is not None else None,
            "text": self.text,
            "speaker": self.speaker,
        }


@dataclass
class Transcript:
    source: str
    segments: list[Segment] = field(default_factory=list)
    language: str | None = None
    detail: str | None = None
    validation: Validation | None = None
    #: The English rendering, when this transcript is not in English. Set after the fact by
    #: the transcript task, because translating costs money and only the final transcript
    #: earns it — an interim auto-caption track that Whisper is about to replace does not.
    translation: dict[str, Any] | None = None
    #: How a `bloomwinnow_audio` transcript was made, part by part: which seat or model
    #: answered, by which way, at what cost, how the parts were joined. None for every other
    #: source, and left out of `as_dict` then so a Whisper transcript is byte-for-byte what it
    #: was before this field existed.
    transcription: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        """The shape `transcript.schema.json` describes, ready to write."""
        out: dict[str, Any] = {
            "source": self.source,
            "language": self.language,
            "detail": self.detail,
            "validation": self.validation.as_dict() if self.validation else None,
            "translation": self.translation,
            "segments": [segment.as_dict() for segment in self.segments],
        }
        if self.transcription is not None:
            out["transcription"] = self.transcription
        return out

    @property
    def characters(self) -> int:
        return sum(len(segment.text) for segment in self.segments)


@dataclass
class CaptionTracks:
    """Everything yt-dlp can tell us about what this video's captions are.

    Both tracks are fetched, not just the best one. The manual track cannot be checked
    without the automatic one to check it against — the automatic track is the only
    independent statement about what the audio actually says.
    """

    manual: Transcript | None = None
    auto: Transcript | None = None
    #: The language YouTube heard, from the native automatic-caption track.
    detected_language: str | None = None
    #: What the uploader's metadata claims, used only when there is no automatic track.
    declared_language: str | None = None
    duration_seconds: float | None = None
    #: YouTube's most-replayed graph, when the platform has one for this video.
    #:
    #: Carried here because this is the only place the worker already holds the full yt-dlp
    #: info dict for a YouTube video — the probe that decides which caption tracks to fetch
    #: has it in hand. Asking for it separately would be a second network round trip for
    #: something already on the desk.
    heatmap: list[dict] | None = None


def _native_auto_language(info: dict) -> str | None:
    """The language of the video's own ASR track, or None when it cannot be told.

    Harder than it looks, because `automatic_captions` mixes three things and YouTube does
    not label them consistently:

      - the ASR of this video's audio;
      - up to ~160 machine translations of it into every language YouTube supports. Most are
        named plainly ("Bengali", "Afrikaans") rather than "English from Japanese", so a name
        alone does not identify them, and they are all offered as json3;
      - unnamed, vtt-only entries that simply mirror the manual subtitle languages. Four of
        the six calibration videos have exactly these and no ASR at all.

    So there are only two signals worth trusting. A `-orig` suffix is definitive: YouTube
    adds it to the original-audio track precisely when translations exist alongside it.
    Failing that, the video's declared language names the original audio, and an
    automatic-captions entry for it is that audio's ASR.

    Anything else returns None. An earlier version fell back to "the shortest key", which on
    a video with the full translation list would have reported the audio as Afar — and a
    wrong detected language is worse than none, because it turns the language check from a
    translation detector into a random rejector of genuine captions.
    """
    tracks = (info or {}).get("automatic_captions") or {}
    if not tracks:
        return None

    def usable(key: str) -> bool:
        return any(
            (fmt.get("name") or "") and fmt.get("ext") == "json3"
            for fmt in tracks.get(key) or []
        )

    declared = str(info.get("language") or "").lower() or None
    declared_base = declared.split("-", 1)[0] if declared else None

    def base(key: str) -> str:
        return key.removesuffix("-orig").split("-", 1)[0].lower()

    originals = sorted(key for key in tracks if key.endswith("-orig") and usable(key))

    # A video with YouTube's auto-dubbing has one -orig track per dubbed language: the
    # channel this was found on has eighteen, from Arabic to Ukrainian. Taking the first
    # alphabetically gave Arabic for an English talk — the same mistake as picking the
    # shortest key, wearing a different hat. Only the declared language can break the tie.
    if len(originals) == 1:
        return originals[0]
    if originals and declared_base:
        for key in originals:
            if base(key) == declared_base:
                return key
        # Dubbed into languages that do not include the one the uploader declared: we cannot
        # say which track is the real audio, and guessing picks a language at random.
        return None
    if originals:
        return None

    if declared:
        for candidate in (declared, declared_base):
            if candidate and candidate in tracks and usable(candidate):
                return candidate

    return None


def fetch_tracks(
    video_id: str, workdir: Path | None = None, url: str | None = None
) -> CaptionTracks:
    """Both caption tracks plus the metadata needed to judge them."""
    import yt_dlp  # imported lazily: the base install does not carry it

    target = media_url(video_id, url)
    if not has_caption_tracks(target):
        info = _probe(yt_dlp, video_id, target)
        return CaptionTracks(
            declared_language=(info or {}).get("language") or None,
            duration_seconds=float(info["duration"]) if (info or {}).get("duration") else None,
            # A video with no captions still has a most-replayed graph, and a free report of
            # it still wants one. Reading it only on the path that has captions would have
            # made the section silently absent for exactly the videos with least else in them.
            heatmap=normalise_heatmap((info or {}).get("heatmap")),
        )

    info = _probe(yt_dlp, video_id, target)
    if info is None:
        return CaptionTracks()

    tracks = CaptionTracks(
        declared_language=(info.get("language") or None),
        duration_seconds=float(info["duration"]) if info.get("duration") else None,
        heatmap=normalise_heatmap(info.get("heatmap")),
    )

    manual_languages = list((info.get("subtitles") or {}).keys())
    preferred = [lang for lang in LANGUAGE_PREFERENCE if lang in manual_languages]
    if preferred:
        tracks.manual = _fetch_one(yt_dlp, video_id, preferred, auto=False, workdir=workdir)
        if tracks.manual:
            tracks.manual.source = "youtube_manual"

    auto_key = _native_auto_language(info)
    if auto_key:
        tracks.detected_language = auto_key.removesuffix("-orig")
        tracks.auto = _fetch_one(yt_dlp, video_id, [auto_key], auto=True, workdir=workdir)
        if tracks.auto:
            tracks.auto.source = "youtube_auto"

    log.info(
        "captions for %s: manual=%s auto=%s detected=%s",
        video_id,
        len(tracks.manual.segments) if tracks.manual else None,
        len(tracks.auto.segments) if tracks.auto else None,
        tracks.detected_language,
    )
    return tracks


def fetch_heatmap(video_id: str, url: str | None = None) -> list[dict] | None:
    """The most-replayed graph for one video, fetched on its own.

    The transcript path gets this for free from a probe it was making anyway; this exists for
    the backfill, where there is no transcript work to hang it on. Public rather than reaching
    into `_probe` from the CLI: a caller outside this module should not have to know that
    fetching a graph means asking for caption metadata.
    """
    import yt_dlp  # noqa: PLC0415 - imported lazily, like everywhere else here

    # `swallow=False`, and the distinction is the whole reason this argument exists. `_probe`
    # returns None both for "asked YouTube, it has no graph" and for "could not ask" — which
    # is fine where it is used to choose caption tracks, and wrong here. The backfill records
    # that a video *has been checked* so it is not asked again, and recording that against a
    # video we failed to reach turns a transient failure into a permanent answer. Watched it
    # happen: a deleted video reported as "YouTube has none for it" and marked checked, in a
    # run whose own summary said nothing had failed.
    info = _probe(yt_dlp, video_id, url, swallow=False)
    return normalise_heatmap((info or {}).get("heatmap"))


def normalise_heatmap(raw: Any) -> list[dict] | None:
    """yt-dlp's heatmap in this project's field names, or None if there is not one.

    Renamed rather than stored as-is because every other duration in this system is
    `...Seconds` and a single field called `start_time` in a document full of
    `startSeconds` is the kind of inconsistency that gets read wrong once and then copied.

    Every row is checked. yt-dlp's shape is stable today — measured against a 19-second video
    and an 1,120-second one, both returning exactly 100 buckets with values from 0 to 1 — but
    this is a third party's undocumented field, and a malformed row reaching the renderer
    would be a `NaN%` in somebody's report. A row that does not parse is dropped; if that
    leaves nothing, the answer is None rather than an empty list, because "the platform has no
    graph for this video" and "we could not read the graph" should not both render as silence
    without at least being the same silence.
    """
    if not isinstance(raw, list) or not raw:
        return None

    buckets: list[dict] = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        try:
            start = float(row["start_time"])
            end = float(row["end_time"])
            value = float(row["value"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (start >= 0 and end >= start and 0 <= value <= 1):
            continue
        buckets.append({"startSeconds": start, "endSeconds": end, "value": value})

    return buckets or None


def _probe(
    yt_dlp: Any, video_id: str, url: str | None = None, swallow: bool = True
) -> dict | None:
    """Metadata only. One call, so the two caption downloads can be targeted rather than
    asking YouTube for every language and finding out afterwards.

    `swallow` decides what a failure means to the caller. For caption selection it means "we
    cannot tell", None is the right answer and the transcript path carries on. For anything
    that *records* the result, None is ambiguous — it reads identically to a successful probe
    of a video with nothing to report — so the caller needs the exception.
    """
    options = {"skip_download": True, "quiet": True, "no_warnings": True}
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            return ydl.extract_info(media_url(video_id, url), download=False)
    except Exception as error:  # noqa: BLE001 - any failure here means "we cannot tell"
        log.warning("could not probe %s: %s", video_id, str(error)[:300])
        if not swallow:
            raise
        return None


def _fetch_one(
    yt_dlp: Any,
    video_id: str,
    languages: list[str],
    auto: bool,
    workdir: Path | None,
) -> Transcript | None:
    with tempfile.TemporaryDirectory(dir=workdir) as tmp:
        out = Path(tmp)
        options = {
            "skip_download": True,
            "writesubtitles": not auto,
            "writeautomaticsub": auto,
            "subtitleslangs": languages,
            "subtitlesformat": "json3",
            "outtmpl": str(out / "%(id)s.%(ext)s"),
            "quiet": True,
            "no_warnings": True,
        }
        if _download_captions(yt_dlp, options, video_id) is None:
            return None
        files = sorted(out.glob(f"{video_id}*.json3"))
        if not files:
            return None
        transcript = _parse_json3(files[0])
        transcript.language = _language_of(files[0])
        transcript.detail = files[0].name
        if transcript.characters < MIN_USABLE_CHARACTERS:
            return None
        return transcript


#: YouTube throttles the caption endpoint, and a 429 there is a "come back later", not a
#: "there are no captions". Retried rather than treated as absent, because treating it as
#: absent would silently fall through to Whisper and produce a worse transcript.
_CAPTION_ATTEMPTS = 3
_CAPTION_BACKOFF_SECONDS = 3


def _download_captions(yt_dlp: Any, options: dict[str, Any], video_id: str) -> dict | None:
    url = f"https://www.youtube.com/watch?v={video_id}"
    for attempt in range(1, _CAPTION_ATTEMPTS + 1):
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                return ydl.extract_info(url, download=True)
        except yt_dlp.utils.DownloadError as error:
            message = str(error)
            retryable = "429" in message or "Too Many Requests" in message
            if not retryable or attempt == _CAPTION_ATTEMPTS:
                log.warning("caption download failed for %s: %s", video_id, message[:300])
                return None
            wait = _CAPTION_BACKOFF_SECONDS * 2 ** (attempt - 1)
            log.warning(
                "caption endpoint rate-limited for %s, retrying in %ds (attempt %d/%d)",
                video_id,
                wait,
                attempt,
                _CAPTION_ATTEMPTS,
            )
            time.sleep(wait)
    return None


def _language_of(path: Path) -> str | None:
    # yt-dlp names caption files `<id>.<lang>.json3`.
    match = re.match(r"^.+\.([A-Za-z0-9-]+)\.json3$", path.name)
    return match.group(1) if match else None


def _parse_json3(path: Path) -> Transcript:
    """Parse YouTube's json3 caption format into segments.

    json3 is the only caption format YouTube serves that carries reliable per-event start
    times and durations; VTT would need re-parsing of its own cue syntax and loses the
    distinction between a cue break and a sentence break.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    segments: list[Segment] = []

    for event in data.get("events", []):
        start_ms = event.get("tStartMs")
        if start_ms is None:
            continue
        text = "".join(part.get("utf8", "") for part in event.get("segs", []) or [])
        text = text.replace("\n", " ").strip()
        if not text:
            continue
        duration_ms = event.get("dDurationMs")
        segments.append(
            Segment(
                start_seconds=start_ms / 1000,
                end_seconds=(start_ms + duration_ms) / 1000 if duration_ms else None,
                text=text,
            )
        )

    return Transcript(source="youtube_auto", segments=_merge_rolling(segments))


def _merge_rolling(segments: list[Segment]) -> list[Segment]:
    """Drop the duplicated prefixes YouTube's rolling auto-captions produce.

    Automatic captions repeat the previous cue's tail at the head of the next one so the text
    scrolls smoothly on screen. Read as a transcript, that repetition is noise.
    """
    cleaned: list[Segment] = []
    for segment in segments:
        if cleaned and segment.text.startswith(cleaned[-1].text):
            remainder = segment.text[len(cleaned[-1].text) :].strip()
            if not remainder:
                continue
            segment = Segment(
                start_seconds=segment.start_seconds,
                end_seconds=segment.end_seconds,
                text=remainder,
            )
        cleaned.append(segment)
    return cleaned


#: Below this, a duration is not a measurement. faster-whisper emits segments spanning 0.02 s;
#: a rate computed from that is arithmetic, not evidence.
#:
#: **This is deliberately not a speech-rate rule.** One was shipped on 2026-09-16 at 8 words a
#: second and withdrawn the same day, because the denominator is not a measurement either:
#: 59.0% of the 17,219 stored Whisper segments have a duration that is a whole number of
#: seconds -- 2.00 s is 19.0% of them, 1.00 s is 15.7% -- and **38.2% of everything that rule
#: dropped had a duration of exactly 1.00 s.** A 14-word sentence that really took 1.4 s reads
#: as 14 words a second once the boundary snaps to 1.00, so the rule deleted ordinary speech:
#: "I think this is a really, really interesting research question.", "Thank you. All right.
#: Who else wants to say something?". No threshold separated the populations, because the
#: fault it was reading lives in the clock, not in the words.
#:
#: What is left of it is this: a segment can be short enough that the clock is plainly broken.
#: Set at 0.05 s on the measured population rather than inherited. Of the 9 segments with 6+
#: words below it, 8 are physically impossible (17 to 37 words inside 0.02 s) and one is real.
#: Raising it to 0.10 s would add 7 more, of which 3 read as ordinary speech -- precision falls
#: as the threshold rises, so it stays where the evidence is strongest. See CALIBRATION.md.
MIN_MEASURABLE_SECONDS = 0.05

#: Words below which an unmeasurable duration says nothing. "Yeah." in 0.06 s is a clipped
#: timestamp on a real word, not an impossible sentence.
MIN_WORDS_FOR_BROKEN_CLOCK = 6

#: Longest repeating unit a loop is searched for. Loops repeat phrases, not just words:
#: "do a lot of math and you can" is eight words long and repeats three times inside one
#: segment. A five-word window missed it.
LOOP_MAX_PHRASE_WORDS = 10

#: A phrase this short is a stammer before it is a loop, so it needs far more repeats.
#:
#: This split is the difference between catching invention and deleting disfluency. Real
#: speakers repeat one or two words two to four times and then carry on -- "As as as as higher
#: noise in our noise estimates.", "Yeah, yeah, yeah. Yeah, you can use any kind of it. But
#: these are the requirements." Dropping those costs the whole segment, including the sentence
#: attached to the stammer. Whisper's loops repeat six, thirteen, thirty times.
LOOP_STAMMER_MAX_WORDS = 2
LOOP_STAMMER_REPEATS = 6

#: Four or more words repeated three times is not something a person does mid-sentence.
LOOP_PHRASE_REPEATS = 3

#: Below this, an identical neighbour is conversation rather than invention.
#:
#: Measured, and the reason this rule has a floor at all: without one it flags 89 single-word
#: segments across the corpus -- "Yeah." / "Yeah.", "Bye." five times at the end of a call,
#: "Okay.", "Right.", and the Chinese backchannel particles the model transcribes one per
#: segment. Two people agreeing is not a hallucination. At four words and above, every one of
#: the 87 matches in the corpus was a loop.
DUPLICATE_MIN_WORDS = 4

_PUNCTUATION = re.compile(r"[^\w\s]")


def _comparable_words(text: Any) -> list[str]:
    """Lowercased, punctuation-free words, for comparing text against text.

    Whisper punctuates the same repeated clause differently on each repeat -- "I don't know,"
    then "I don't know." -- so a comparison that respects punctuation sees a loop as unique
    sentences and lets it through.
    """
    return _PUNCTUATION.sub(" ", str(text or "").lower()).split()


def _longest_repeat(words: list[str]) -> tuple[int, int]:
    """(repeats, phrase length) of the most-repeated immediately-repeating phrase.

    Every starting offset is searched, not only those aligned to the phrase length, because a
    loop rarely begins at a segment boundary: the corpus cases start mid-segment, after a
    fragment of the previous real sentence -- "year. It was so new." six times, "it's a very,
    very, ..." thirteen times. Anchoring the search at the start of the segment finds 9 of
    the corpus's 16 loops and misses every one of those.
    """
    best = (0, 0)
    for size in range(1, LOOP_MAX_PHRASE_WORDS + 1):
        index = 0
        while index + size <= len(words):
            phrase = words[index : index + size]
            repeats = 1
            after = index + size
            while after + size <= len(words) and words[after : after + size] == phrase:
                repeats += 1
                after += size
            if repeats > best[0]:
                best = (repeats, size)
            index += size if repeats > 1 else 1
    return best


def _is_loop(text: Any) -> bool:
    """Whether a segment repeats itself past what a speaker does."""
    repeats, size = _longest_repeat(_comparable_words(text))
    if size == 0:
        return False
    needed = LOOP_STAMMER_REPEATS if size <= LOOP_STAMMER_MAX_WORDS else LOOP_PHRASE_REPEATS
    return repeats >= needed


def _has_broken_clock(segment: Any) -> bool:
    """Several words inside a span too short to have contained them."""
    words = len(str(getattr(segment, "text", "") or "").split())
    if words < MIN_WORDS_FOR_BROKEN_CLOCK:
        return False
    start = float(getattr(segment, "start", 0.0) or 0.0)
    end = float(getattr(segment, "end", start) or start)
    return (end - start) < MIN_MEASURABLE_SECONDS


def drop_reason(segment: Any) -> str | None:
    """Which per-segment test drops this, or None to keep it.

    A reason rather than a boolean because the reason is now recorded on the transcript. The
    clock branch deleted 89 real words from `bxv4IkobUPI` and the only trace was a log line;
    "a segment was dropped" and "the clock branch dropped this sentence" are different facts
    and only the second one is actionable by whoever reads the transcript next.
    """
    if _has_broken_clock(segment):
        return "clock"
    if _is_loop(getattr(segment, "text", "")):
        return "loop"
    return None


#: Identical consecutive segments at which a repeat becomes a loop; the first copy is kept. A
#: line said twice is a person. A segment must also have `DUPLICATE_MIN_WORDS` words to count:
#: "Yes." said three times is a person saying yes, not a loop.
LOOP_RUN_MIN_SEGMENTS = 3


def hallucinated_indexes(segments: list[Any]) -> dict[int, str]:
    """Which segments to drop, including the test that needs a segment's neighbours.

    A transcriber's loops cross segment boundaries as often as they sit inside one -- the same
    sentence emitted fifteen times in a row, one per segment -- and nothing that looks at a
    single segment can see that.
    """
    comparable = [" ".join(_comparable_words(getattr(s, "text", ""))) for s in segments]
    drop: dict[int, str] = {}
    for index, segment in enumerate(segments):
        reason = drop_reason(segment)
        if reason:
            drop[index] = reason
    # A line said twice is kept whole (people do say a line twice); a run of identical
    # consecutive segments is a loop, and its first copy is kept. A segment must have
    # `DUPLICATE_MIN_WORDS` words to count, so "Yes." said three times is a person.
    start = 0
    while start < len(comparable):
        end = start + 1
        while (
            len(comparable[start].split()) >= DUPLICATE_MIN_WORDS
            and end < len(comparable)
            and comparable[end] == comparable[start]
            and end not in drop
            and start not in drop
        ):
            end += 1
        if end - start >= LOOP_RUN_MIN_SEGMENTS:
            for index in range(start + 1, end):
                drop[index] = "duplicate"
        start = end
    return drop


#: Words below which a dropped segment is not worth recording.
#:
#: The same six-word floor the clock branch uses. Below it a drop is a backchannel word with a
#: clipped timestamp, and recording every one of those would bury the drop that matters.
MIN_RECORDED_DROP_WORDS = 6


def filter_hallucinations(
    spoken: list[Any],
) -> tuple[list[Segment], list[str], list[DroppedSegment]]:
    """The rule-based filter over anything shaped like a transcriber's segments.

    Takes objects with `.text`, `.start` and `.end`. Returns the kept segments, the text of
    everything dropped, and the long drops, recorded.
    """
    drop = hallucinated_indexes(spoken)
    kept: list[Segment] = []
    dropped: list[str] = []
    #: Only the long ones, and they go on the transcript rather than only into the log.
    recorded: list[DroppedSegment] = []
    for index, s in enumerate(spoken):
        text = s.text.strip()
        if index in drop:
            dropped.append(text)
            words = len(text.split())
            # Recorded here, on the transcript, rather than only in the log: **the filter
            # destroys the evidence of its own cost.** A stored transcript cannot contain what
            # was removed from it, so the cost can never be re-measured afterwards. Querying
            # the corpus for the segments the clock branch targets returns 9 hits from the
            # 17,219 segments produced before the filter existed and 0 from the 2,248 since —
            # not because it stopped happening, but because those are exactly the segments
            # being deleted, and the only other record was a log that rotates.
            if words >= MIN_RECORDED_DROP_WORDS:
                recorded.append(
                    DroppedSegment(
                        text=text,
                        start_seconds=float(s.start),
                        end_seconds=float(s.end),
                        words=words,
                        reason=drop[index],
                    )
                )
            continue
        kept.append(Segment(start_seconds=s.start, end_seconds=s.end, text=text))
    return kept, dropped, recorded


#: Makes the transcript of an audio file: `(audio path, the automatic track or None, a language
#: hint or None) -> Transcript`. The audio route is the only one.
Transcriber = Callable[[Path, "Transcript | None", "str | None"], "Transcript"]


#: Attempts at the audio download. YouTube throttles this IP with a transient 403 on about one run
#: in three (measured 2026-12-16 and seen again 2026-12-18, on both a 5-minute and a 28-minute
#: video), and before this the first one ended the transcript task.
AUDIO_DOWNLOAD_ATTEMPTS = 4


def download_audio(
    video_id: str, dest_dir: Path, url: str | None = None, attempts: int = AUDIO_DOWNLOAD_ATTEMPTS
) -> Path:
    """Audio only, which is all the transcriber needs and a fraction of the bytes.

    A transient failure (the throttling 403, a timeout, a reset) is retried with the same
    signs and the same rising backoff the video download uses; a settled one (private, removed,
    age-gated) is not, because retrying it only delays arriving at the same answer.
    """
    import yt_dlp

    from . import gemini_file  # noqa: PLC0415 - the shared definition of "transient"

    options = {
        "format": "bestaudio/best",
        "outtmpl": str(dest_dir / "%(id)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "128"}
        ],
    }
    target = media_url(video_id, url)
    for attempt in range(1, max(1, attempts) + 1):
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                ydl.download([target])
            break
        except Exception as caught:  # noqa: BLE001 - yt-dlp raises a family of these
            transient = any(
                sign in str(caught).lower() for sign in gemini_file.TRANSIENT_DOWNLOAD_SIGNS
            )
            if not transient or attempt >= max(1, attempts):
                raise
            log.warning(
                "yt-dlp audio attempt %d/%d for %s failed transiently (%s); retrying",
                attempt,
                attempts,
                video_id,
                str(caught)[:120],
            )
            # A half-written file from the failed attempt must not be picked up below.
            for leftover in dest_dir.glob(f"{video_id}.*"):
                leftover.unlink()
            time.sleep(gemini_file.DOWNLOAD_BACKOFF_SECONDS * attempt)

    produced = sorted(dest_dir.glob(f"{video_id}.*"))
    if not produced:
        raise RuntimeError(f"yt-dlp produced no audio for {video_id}")
    return produced[0]


def for_upload(
    video_id: str,
    media_path: Path,
    max_whisper_minutes: float = DEFAULT_WHISPER_MAX_MINUTES,
    transcriber: Transcriber | None = None,
) -> Transcript:
    """The transcript for a file that came off someone's disk.

    Straight to the transcriber: an upload serves no caption tracks, so the whole validation ladder
    above — manual against automatic, language, coverage, agreement — has nothing to weigh
    and nothing to choose between. The audio is extracted with ffmpeg rather than yt-dlp and
    handed to exactly the same transcriber, so an uploaded transcript and a YouTube one are
    the same kind of artefact.
    """
    from . import media as media_module

    with tempfile.TemporaryDirectory(prefix="vid2lang-upload-") as tmp:
        audio = media_module.extract_audio(media_path, Path(tmp))
        minutes = _duration_minutes(audio)
        if minutes > max_whisper_minutes:
            # The same ceiling a URL video gets, and here it is the end of the line: there is
            # no caption track to fall back to, so the run says so rather than pretending.
            return Transcript(
                source="none_no_speech",
                segments=[],
                language=None,
                detail=(
                    f"{minutes:.0f} minutes is past the {max_whisper_minutes:.0f}-minute "
                    "transcription ceiling, and an upload has no captions to fall back to"
                ),
                validation=Validation(
                    manual_accepted=False,
                    checks=[],
                    note=f"not transcribed: longer than {max_whisper_minutes:.0f} minutes",
                ),
            )
        if transcriber is None:
            raise TranscriptUnavailable(
                "transcription_failed", f"no transcriber was given for {video_id}"
            )
        return transcriber(audio, None, None)


def _duration_minutes(path: Path) -> float:
    """Length of an audio file in minutes, for the transcription ceiling."""
    from . import media as media_module

    try:
        return float(media_module.probe(path)["durationSeconds"]) / 60
    except Exception:  # noqa: BLE001 - an unreadable duration should not block a transcript
        return 0.0


#: Mirrors TranscriptFailureReason in packages/shared/src/types/firestore.ts.
#:
#: `no_speech` is deliberately absent. A video with nothing said in it produces a *successful*
#: transcript whose source is `none_no_speech` — a true account of the audio — and the API
#: that reports captions maps that to a failure for its own callers, because "there will
#: never be captions here" is what they need to hear. It is not a failure of transcription
#: and the worker does not record it as one.
TRANSCRIPT_FAILURE_REASONS = (
    "video_unavailable",
    "too_long",
    "transcription_failed",
    # A subscription seat refused the audio on content grounds, which is final: asking again
    # is refused again, and the paid call never takes a refusal. Not retryable: shared types it
    # as such (TRANSCRIPT_FAILURE_RETRYABLE) and Functions passes it through. The refusal's kind
    # and detail are kept in the message.
    "transcription_refused",
)


class TranscriptUnavailable(Exception):
    """No transcript could be made, and why — decided here, not read back out of a message.

    The reason travels as a field because the caller branches on it: `video_unavailable` and
    `too_long` are permanent, `transcription_failed` is worth another attempt. Parsing that
    distinction out of an error string would hold until the first reword and then mislabel a
    transient failure as permanent, silently.
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        assert reason in TRANSCRIPT_FAILURE_REASONS, reason
        self.reason = reason


class AudioDownloadFailed(TranscriptUnavailable):
    """The video is readable but its audio could not be fetched, after every attempt.

    A distinct type because it is the one `transcription_failed` that is worth running again
    on its own, later: nothing was asked of any transcriber and nothing was spent. A refused or
    failed audio ask is also `transcription_failed`, and re-running that automatically could
    spend again, so the daemon re-queues this type only.
    """


def _unreadable(video_id: str, url: str | None) -> bool:
    """Whether the video cannot be read at all, asked structurally rather than by message.

    One metadata probe with `swallow=False`, so a failure raises instead of returning the
    `None` that also means "a video with nothing to report". If it raises, the video is gone
    or locked; if it answers, the video is there and the trouble was ours.

    Costs one network call, only on the path where a transcript has already failed. That is
    the price of the alternative being a substring match on yt-dlp's error text.
    """
    import yt_dlp  # imported lazily, as everywhere else in this module

    try:
        _probe(yt_dlp, video_id, url, swallow=False)
    except Exception:  # noqa: BLE001 - the raise *is* the signal
        return True
    return False


def for_video(
    video_id: str,
    max_whisper_minutes: float | None = None,
    on_interim: Callable[[Transcript], None] | None = None,
    on_rejected: Callable[[Transcript], None] | None = None,
    url: str | None = None,
    captions_only: bool = False,
    transcriber: Transcriber | None = None,
) -> Transcript:
    """The report transcript: a validated manual track, else audio, else the auto track.

    `transcriber` makes the transcript of the downloaded audio (the audio route). It is called
    `(audio, auto, language)`. There is no default and no fallback: with none given, a video that
    needs transcribing fails typed rather than running something else.

    The audio is transcribed whenever there is no *validated* manual track, whether or not an
    automatic one exists, because an automatic track is YouTube's ASR of the same audio and the
    reason to prefer the audio transcript is that it is the better transcription.

    The automatic track is still published first, through `on_interim`, so a report has real
    words in it within seconds rather than waiting out the transcription. The upgrade replaces
    it by the same path that already exists for reports written against an engine's own
    paraphrase.
    """
    tracks = fetch_tracks(video_id, url=url)
    validation = validate_manual(
        tracks.manual,
        tracks.auto,
        tracks.duration_seconds,
        tracks.detected_language,
        tracks.declared_language,
    )

    if tracks.manual is not None and validation.manual_accepted:
        tracks.manual.validation = validation
        return tracks.manual

    if tracks.auto is not None and on_interim is not None:
        interim = replace(tracks.auto, validation=validation)
        on_interim(interim)

    if captions_only:
        # A free job that did not ask for the audio to be transcribed. Captions for a large
        # channel take minutes and transcribing a long video takes a seat's minutes, so running
        # it because none of the captions validated would be spending a resource nobody offered.
        #
        # This is not a change to the floor: an audio transcript still beats an automatic one
        # wherever both exist. It decides whether one is made at all.
        note = "transcription not requested for this job"
        if tracks.auto is not None:
            return replace(tracks.auto, validation=replace(validation, note=note))
        if tracks.manual is not None:
            return replace(tracks.manual, validation=replace(validation, note=note))
        raise TranscriptUnavailable(
            "video_unavailable" if _unreadable(video_id, url) else "transcription_failed",
            f"no captions for {video_id} and transcription was not requested",
        )

    ceiling = DEFAULT_WHISPER_MAX_MINUTES if max_whisper_minutes is None else max_whisper_minutes
    duration_minutes = (tracks.duration_seconds or 0) / 60
    if ceiling and duration_minutes > ceiling:
        note = (
            "transcription skipped: over length setting "
            f"({duration_minutes:.0f} min > {ceiling:.0f} min)"
        )
        log.info("%s for %s", note, video_id)
        if tracks.auto is not None:
            return replace(tracks.auto, validation=replace(validation, note=note))
        # Nothing else to fall back to. A rejected manual track is still better than no
        # transcript at all, and the validation travelling with it says not to trust it.
        if tracks.manual is not None:
            return replace(tracks.manual, validation=replace(validation, note=note))
        # `too_long` without asking anything else: the duration came from the probe that
        # already succeeded, so the video is readable and the length is the whole reason.
        raise TranscriptUnavailable("too_long", f"no transcript available for {video_id}: {note}")

    log.info("no validated manual captions for %s, transcribing", video_id)
    #: A transcriber that can say now that it cannot answer is asked before the audio is fetched.
    preflight = getattr(transcriber, "ready", None)
    if callable(preflight):
        preflight()
    downloading = True
    try:
        with tempfile.TemporaryDirectory() as tmp:
            audio = download_audio(video_id, Path(tmp), url=url)
            downloading = False
            # The automatic track goes in so the per-window coverage guard can run while
            # the audio is still on disk. `for_video` deletes the temporary directory on the
            # way out, and the guard needs the bytes, not just the text.
            if transcriber is None:
                raise TranscriptUnavailable(
                    "transcription_failed", f"no transcriber was given for {video_id}"
                )
            spoken = transcriber(
                audio, tracks.auto, tracks.detected_language or tracks.declared_language
            )
    except TranscriptUnavailable:
        raise
    except Exception as error:
        # The common shape of a private, removed or region-locked video: the metadata probe
        # swallowed its failure and returned no tracks, so we arrived here and the audio
        # download is what actually broke. Ask structurally which it was rather than reading
        # yt-dlp's message, and fall back to the retryable reason when the video is fine and
        # the fault was ours.
        reason = "video_unavailable" if _unreadable(video_id, url) else "transcription_failed"
        failure = (
            AudioDownloadFailed
            if downloading and reason == "transcription_failed"
            else TranscriptUnavailable
        )
        raise failure(reason, f"could not transcribe {video_id}: {error}") from error

    if tracks.auto is not None and spoken.segments:
        guard = check_whisper(spoken, tracks.auto)
        # The same comparison as before, named for what is compared.
        guard = Check("audio_agreement", guard.passed, guard.detail)
        validation = replace(validation, checks=[*validation.checks, guard])
        if not guard.passed:
            # **A rejected transcript is evidence, and rejecting it destroyed the evidence.**
            #
            # The same principle the drop filter already follows: a stored transcript cannot
            # contain what was removed from it, so the cost of a guard can never be
            # re-measured afterwards. `f8gJH7nmCKI` is the case — it was rejected at 0.63 by
            # a comparator that could not see Greek, and the transcript that would settle
            # whether that was a true or a false rejection no longer exists anywhere.
            #
            # Never fatal: a transcript that is otherwise fine must not fail because an
            # archival write did.
            if on_rejected is not None:
                try:
                    on_rejected(spoken)
                except Exception:  # noqa: BLE001 - archival only
                    log.warning(
                        "could not preserve the rejected transcript for %s",
                        video_id,
                        exc_info=True,
                    )
            return replace(tracks.auto, validation=replace(validation, note=guard.detail))

    # The transcriber's own findings win where it has them. `validation` here describes the *manual*
    # track -- "no manual caption track" -- and overwriting with it threw away the speech
    # check, which is the only record of why a report has no transcript.
    if spoken.validation is not None:
        spoken.validation = replace(
            spoken.validation,
            checks=[*validation.checks, *spoken.validation.checks],
        )
    else:
        spoken.validation = validation
    return spoken
