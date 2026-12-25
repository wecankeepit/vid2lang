"""Arm A-prime: the same Gemini analysis, from an uploaded file rather than a URL.

Not a second engine and not a fidelity experiment — that one was declined, because Gemini
already out-reads the file-based arm on on-screen text (docs/COMPARE-FINDINGS.md). This is a
*coverage* fallback. Gemini will not fetch a private, unlisted, region-locked or age-gated
video, but it will happily analyse the bytes if you hand them over, and yt-dlp on the owner's
own machine can get bytes the cloud cannot.

So everything about the request is deliberately identical to Arm A: same model, same prompt
(read from the emitted `schema/prompt.json`, not retyped here), same JSON Schema, same low
media resolution, and countTokens before generate so the cost is measured rather than
assumed. The only difference is where the video came from, and that shows up in exactly one
place: `arm_variant: file` in the front matter.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .log import get
from .render import SCHEMA_DIR, load_schema

log = get("gemini_file")

MODEL = "gemini-3.8-flash"

#: How long to wait for the Files API to finish processing an upload before giving up.
#: Processing is proportional to video length and is usually seconds; a video that has not
#: become ACTIVE in ten minutes is not going to.
ACTIVE_TIMEOUT_SECONDS = 600
ACTIVE_POLL_SECONDS = 3

#: The Files API ceiling is 2 GB per file and 20 GB per project. The height caps below keep a
#: normal video far under both, and the upload is the slow part either way.
#:
#: **One decision, by purpose.** A caller names what the file is for and gets the height that
#: purpose was measured at; nothing else picks a height. Two constants edited separately would
#: drift, and the two purposes genuinely differ in what they are allowed to lose.
MAX_HEIGHT_BY_PURPOSE: dict[str, int] = {
    #: Approved 2026-12-16 after a matched-audio comparison on `c_-LyaCkuw0`, a 2h12m lecture:
    #: at 480p the answer kept **all 32** of 720p's on-screen-text entries (34 to 32) and the
    #: **same 545 transcript words** over the same span, for $0 either way.
    "analysis": 480,
    #: **Stays at 720 deliberately.** Nothing has measured 480p for the pictures route, and
    #: the comparison above is the case most favourable to a lower resolution: slide text is
    #: large and still. Eyes describes motion, people and small objects at a distance, which
    #: is where a resolution drop would cost something if it costs anything. Lower this only
    #: after a probe on that content.
    "eyes": 720,
}


#: Same budget Arm A splits on, so a video that chunks in one arm chunks in the other.
INPUT_TOKEN_BUDGET = 900_000


class GeminiFileError(RuntimeError):
    def __init__(self, message: str, kind: str = "internal") -> None:
        super().__init__(message)
        self.kind = kind


def prompt() -> dict[str, str]:
    """The prompt Arm A sends, read from the emitted contract rather than duplicated.

    A prompt retyped on the other side of a language boundary is a prompt that drifts, and
    the entire value of this arm is that the report is the same report.
    """
    path = SCHEMA_DIR / "prompt.json"
    if not path.is_file():
        raise GeminiFileError(
            f"{path} is missing; run `pnpm --filter @vid2lang/shared schema` to emit it"
        )
    return json.loads(path.read_text(encoding="utf-8"))


def probe(video_id: str, url: str | None = None) -> dict:
    """What the platform knows about this video, read off the media rather than an API.

    Facebook has no Data API this project can call and a Cloud Function cannot run yt-dlp, so
    a Facebook job is created from the URL alone with placeholder title and duration. This is
    where the real values come from, on the worker, at claim time.
    """
    import yt_dlp

    target = url or f"https://www.youtube.com/watch?v={video_id}"
    with yt_dlp.YoutubeDL({"skip_download": True, "quiet": True, "no_warnings": True}) as ydl:
        return ydl.extract_info(target, download=False) or {}


#: Longest title worth putting in a list row or a filename.
MAX_TITLE = 120


def title_from(info: dict) -> str:
    """A title for a platform that does not have them.

    A Facebook reel has no title field: yt-dlp returns the whole post body, which for these
    is sixteen hundred characters of bilingual text and hashtags. Used raw it becomes the
    report's H1, the Reports list row, and part of a filename.

    The first line of the post is what a person would have written as a title if asked, so
    that is what this takes — cut at a word boundary if it is still too long.
    """
    for candidate in (info.get("description") or "", info.get("title") or ""):
        first = next((line.strip() for line in candidate.splitlines() if line.strip()), "")
        if not first:
            continue
        if len(first) <= MAX_TITLE:
            return first
        cut = first[:MAX_TITLE].rsplit(" ", 1)[0]
        return f"{cut or first[:MAX_TITLE]}…"
    return f"Facebook video {info.get('id', '')}".strip()


def upload_date(info: dict) -> str | None:
    """yt-dlp gives YYYYMMDD; every other date in a report is ISO."""
    raw = str(info.get("upload_date") or "")
    if len(raw) == 8 and raw.isdigit():
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
    return raw or None


#: Measured 2026-12-16: three runs of this exact function against one YouTube video gave
#: two successes and one `HTTP Error 403: Forbidden` on the data fetch. The 403 is transient
#: throttling, not a block -- the same URL downloads seconds later.
TRANSIENT_DOWNLOAD_SIGNS = ("403", "forbidden", "timed out", "connection reset", "temporarily")

#: Rising, and not a token pause. The 403s are YouTube throttling **this IP**, so retrying at
#: once is the one thing guaranteed to make the next attempt worse. 3 s then 6 s costs a run
#: nine seconds in the bad case and recovers a report that would otherwise be lost.
DOWNLOAD_BACKOFF_SECONDS = 3.0


def download(
    video_id: str,
    dest_dir: Path,
    cookies_from_browser: str | None = None,
    url: str | None = None,
    attempts: int = 1,
    *,
    purpose: str,
) -> Path:
    """yt-dlp the best mp4 at or below the height this `purpose` was measured at.

    **`purpose` is required and keyword-only, with no default.** It first had one, `eyes`, on
    the reasoning that an unnamed caller should get the cautious height. That was wrong: a
    default makes dropping the argument *silent*, and dropping it is exactly the edit that
    reverts analysis to 720 while every test still passes -- which is what a mutation run
    showed. No test drives this call site, so nothing in the suite would have caught it. With
    the argument required the same edit is a `TypeError` on the first run instead of a
    resolution nobody chose. There is no sensible default for "what is this file for".

    `cookies_from_browser` is what makes an age-gated video reachable at all: the run got
    here because Gemini was refused, and for age-gated videos yt-dlp is refused too unless it
    can present the owner's own YouTube session. It is opt-in through config because reading
    a browser's cookie jar is not something to do without being asked.
    """
    import yt_dlp

    #: An unknown purpose is a programming error, not something to paper over with a default:
    #: guessing would pick a resolution nobody measured for whatever route was added.
    if purpose not in MAX_HEIGHT_BY_PURPOSE:
        raise ValueError(
            f"no measured height for purpose {purpose!r}; "
            f"known: {sorted(MAX_HEIGHT_BY_PURPOSE)}"
        )
    height = MAX_HEIGHT_BY_PURPOSE[purpose]
    #: The highest any purpose is allowed to take. A video with no stream at or below the
    #: purpose's own height falls back to the nearest at or below THIS -- never above it.
    ceiling = max(MAX_HEIGHT_BY_PURPOSE.values())

    #: `attempts` defaults to 1. The eyes path passes more: a transient 403 is common enough
    #: that asking again is worth it.
    options: dict[str, Any] = {
        #: **Every rung is height-bounded, and the last one stops at the ceiling.**
        #:
        #: The old ladder ended in a bare `best`, which was survivable while every purpose
        #: asked for 720: missing that meant a video with no stream at or below 720 at all,
        #: which essentially does not happen on YouTube. Asking for 480 makes the miss far
        #: likelier, and an unbounded rung would then hand a 1080p or 4K file to a route
        #: planned around a 419 MB window cap and an egress guard -- bigger than anything the
        #: old code could have taken.
        #:
        #: So a video with no stream at or below the purpose's height drops to the nearest at
        #: or below the ceiling, and if even that is missing, yt-dlp fails. Failing is correct:
        #: there is no permitted choice left, and the caller's fallback (the URL route, or a
        #: run that errors) is better than silently uploading a file that breaks the plan.
        "format": (
            f"bestvideo[height<={height}][ext=mp4]+bestaudio[ext=m4a]/"
            f"best[height<={height}]/"
            f"bestvideo[height<={ceiling}][ext=mp4]+bestaudio[ext=m4a]/"
            f"best[height<={ceiling}]"
        ),
        "merge_output_format": "mp4",
        "outtmpl": str(dest_dir / "%(id)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
    }
    if cookies_from_browser:
        options["cookiesfrombrowser"] = (cookies_from_browser,)

    target = url or f"https://www.youtube.com/watch?v={video_id}"
    error: Exception | None = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                ydl.download([target])
            error = None
            break
        except Exception as caught:  # noqa: BLE001 - yt-dlp raises a family of these
            error = caught
            #: Only a transient-looking failure is retried. "Sign in to confirm your age" and
            #: "Video unavailable in your country" are settled answers, and retrying them burns
            #: time to arrive at the same place -- worse on the eyes path, where the caller is
            #: waiting before paying for the window anyway.
            text = str(caught).lower()
            if not any(sign in text for sign in TRANSIENT_DOWNLOAD_SIGNS):
                break
            if attempt < max(1, attempts):
                log.warning(
                    "yt-dlp attempt %d/%d for %s failed transiently (%s); retrying",
                    attempt,
                    attempts,
                    target,
                    str(caught)[:120],
                )
                #: Anything already written is removed before the retry, or `produced[0]`
                #: below could pick up a half-written file from the failed attempt.
                for leftover in dest_dir.iterdir():
                    if leftover.is_file():
                        leftover.unlink()
                time.sleep(DOWNLOAD_BACKOFF_SECONDS * attempt)
    if error is not None:
        # This is the end of the line. Gemini would not fetch it and neither can we, so the
        # run fails with yt-dlp's own words rather than a paraphrase — the reason is usually
        # actionable ("Sign in to confirm your age", "Video unavailable in your country").
        raise GeminiFileError(
            f"yt-dlp could not fetch {target}: {str(error)[:500]}", "unsupported_media"
        ) from error

    produced = sorted(p for p in dest_dir.iterdir() if p.is_file())
    if not produced:
        raise GeminiFileError(f"yt-dlp produced no media for {target}", "unsupported_media")
    media = produced[0]
    log.info("downloaded %s (%.1f MB)", media.name, media.stat().st_size / 1024**2)
    return media


class GeminiFileArm:
    """One video, one Files API upload, one analysis."""

    def __init__(self, api_key: str, report_language: str = "en", audio_only: bool = False) -> None:
        from google import genai

        self.client = genai.Client(api_key=api_key)
        self.prompt = prompt()
        self.report_language = report_language
        #: Set for a file with no video stream at all. Without it the model fills the visual
        #: description in anyway — an audio-only upload came back describing a black
        #: background with white text on it, none of which existed.
        self.audio_only = audio_only

    def system_instruction(self) -> str:
        """The shared system prompt plus the output language, exactly as Arm A composes it.

        The language paragraph is a template in `prompt.json` with one placeholder, so both
        arms substitute into the same words. Composing the sentence here instead would be a
        prompt retyped across a language boundary, which is the thing this file exists to
        avoid.
        """
        template = self.prompt.get("outputLanguage")
        if not template:
            return self.prompt["system"]
        from .translate import language_name

        filled = template.replace("{language}", language_name(self.report_language))
        parts = [self.prompt["system"], filled]
        if self.audio_only and self.prompt.get("audioOnly"):
            parts.append(self.prompt["audioOnly"])
        return "\n\n".join(parts)

    def upload(self, media: Path) -> Any:
        """Upload and wait for ACTIVE.

        The Files API accepts the bytes immediately and processes the video afterwards;
        generating against a file still in PROCESSING fails, so this waits rather than
        letting the analysis discover it.
        """
        uploaded = self._call("files.upload", lambda: self.client.files.upload(file=str(media)))
        deadline = time.monotonic() + ACTIVE_TIMEOUT_SECONDS

        while getattr(uploaded.state, "name", str(uploaded.state)) == "PROCESSING":
            if time.monotonic() > deadline:
                raise GeminiFileError(
                    f"{media.name} was still processing after {ACTIVE_TIMEOUT_SECONDS}s",
                    "transport",
                )
            time.sleep(ACTIVE_POLL_SECONDS)
            uploaded = self._refresh(uploaded.name)

        state = getattr(uploaded.state, "name", str(uploaded.state))
        if state != "ACTIVE":
            raise GeminiFileError(f"{media.name} finished in state {state}", "unsupported_media")

        log.info("uploaded %s as %s", media.name, uploaded.name)
        return uploaded

    def _refresh(self, name: str) -> Any:
        """One Files API poll. A method rather than an inline lambda so the retry wrapper
        does not close over the loop variable it is about to reassign."""
        return self._call("files.get", lambda: self.client.files.get(name=name))

    def count_tokens(self, uploaded: Any) -> int:
        """What the model will charge, measured before anything is spent.

        Arm A does this for the chunking decision; here it also earns its keep as the check
        that the file really is what we think it is before a generate call bills for it.
        """
        from google.genai import types

        response = self._call(
            "countTokens",
            lambda: self.client.models.count_tokens(
                model=MODEL,
                contents=[
                    types.Content(
                        role="user",
                        parts=[
                            types.Part(
                                file_data=types.FileData(
                                    file_uri=uploaded.uri, mime_type=uploaded.mime_type
                                ),
                                # Per-part, exactly as Arm A does it: the Developer API
                                # rejects a generationConfig-level media resolution, and
                                # counting at the default would measure a request we do not
                                # make — and price it at several times the real cost.
                                media_resolution=types.MediaResolution.MEDIA_RESOLUTION_LOW,
                            ),
                            types.Part(text=self.prompt["user"]),
                        ],
                    )
                ],
            ),
        )
        total = getattr(response, "total_tokens", None)
        if not isinstance(total, int):
            raise GeminiFileError("countTokens returned no total", "internal")
        return total

    def analyze(self, uploaded: Any) -> dict[str, Any]:
        """The analysis itself, against the shared JSON Schema."""
        from google.genai import types

        schema = load_schema("analysis")
        response = self._call(
            "generateContent",
            lambda: self.client.models.generate_content(
                model=MODEL,
                contents=[
                    types.Content(
                        role="user",
                        parts=[
                            types.Part(
                                file_data=types.FileData(
                                    file_uri=uploaded.uri, mime_type=uploaded.mime_type
                                ),
                                media_resolution=types.MediaResolution.MEDIA_RESOLUTION_LOW,
                            ),
                            types.Part(text=self.prompt["user"]),
                        ],
                    )
                ],
                config=types.GenerateContentConfig(
                    system_instruction=self.system_instruction(),
                    response_mime_type="application/json",
                    response_json_schema=schema,
                ),
            ),
        )

        text = getattr(response, "text", None)
        if not text:
            raise GeminiFileError("the model returned no output", "invalid_output")
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as error:
            raise GeminiFileError(
                f"the model returned text that is not JSON: {text[:300]}", "invalid_output"
            ) from error

        usage = getattr(response, "usage_metadata", None)
        return {
            "analysis": parsed,
            "input_tokens": getattr(usage, "prompt_token_count", 0) or 0,
            "output_tokens": getattr(usage, "candidates_token_count", 0) or 0,
        }

    def delete(self, uploaded: Any) -> None:
        """Remove the uploaded file.

        The Files API keeps uploads for 48 hours against a 20 GB project quota, and this arm
        exists to run over videos nobody else can see. Leaving them there is both a quota
        leak and a copy of someone's private video sitting on a server for two days.
        """
        try:
            self.client.files.delete(name=uploaded.name)
            log.debug("deleted %s", uploaded.name)
        except Exception:  # noqa: BLE001 - cleanup must not fail a finished analysis
            log.warning("could not delete %s", uploaded.name, exc_info=True)

    def _call(self, label: str, fn: Any, attempts: int = 3) -> Any:
        """Retry the retryable, classify the rest.

        Same shape as Arm A's `withRetry`: quota and transport recover on their own, and
        anything else is a fact about the request that will not change by asking again.
        """
        backoff = (20, 45)
        last: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                return fn()
            except Exception as error:  # noqa: BLE001 - the SDK raises a family of these
                last = error
                kind = classify(error)
                if kind not in ("quota", "transport") or attempt == attempts:
                    raise GeminiFileError(f"{label}: {str(error)[:500]}", kind) from error
                wait = backoff[min(attempt - 1, len(backoff) - 1)]
                log.warning("%s failed (%s), retrying in %ds", label, kind, wait)
                time.sleep(wait)
        raise GeminiFileError(f"{label}: {last}", "internal")


def classify(error: Exception) -> str:
    """Map an SDK error onto RunFailureKind, matching Arm A's classifier."""
    message = str(error).lower()
    if "429" in message or "quota" in message or "resource_exhausted" in message:
        return "quota"
    if "prepayment" in message or "credits are depleted" in message:
        return "quota"
    if any(code in message for code in ("500", "502", "503", "504")) or "timeout" in message:
        return "transport"
    if "unsupported" in message or "too large" in message or "invalid_argument" in message:
        return "unsupported_media"
    return "internal"


def _pricing() -> dict[str, Any]:
    """Gemini's cost model, read from the same emitted contract Arm A prices from.

    Restating the numbers here would mean the same video costs two different amounts
    depending on which path it took, and the whole point of this arm is that it is the same
    Gemini run. The rates themselves — 71 measured video tokens a second rather than the
    documented 100 — come from docs/CALIBRATION.md.
    """
    path = SCHEMA_DIR / "pricing.json"
    if not path.is_file():
        raise GeminiFileError(
            f"{path} is missing; run `pnpm --filter @vid2lang/shared schema` to emit it"
        )
    return json.loads(path.read_text(encoding="utf-8"))["gemini"]


def estimate_input_tokens(duration_seconds: float) -> int:
    seconds = max(0.0, duration_seconds)
    if seconds == 0:
        return 0
    p = _pricing()
    return round(
        p["promptTokens"] + seconds * (p["videoTokensPerSecond"] + p["audioTokensPerSecond"])
    )


def estimate_cost_usd(duration_seconds: float) -> float:
    """What this run is expected to cost, for the budget check before anything is spent."""
    p = _pricing()
    inputs = estimate_input_tokens(duration_seconds)
    return (
        inputs * p["usdPerMillionInput"] + p["assumedOutputTokens"] * p["usdPerMillionOutput"]
    ) / 1_000_000


#: A new prefix on purpose. `analyses/{videoId}/{engine}/{file}` is **readable by any
#: allowlisted client** (`storage.rules`), and the media is the one thing in this flow that
#: must not be: it is a private, unlisted or age-gated video that Gemini would not fetch, and
#: the whole reason it is here is that the owner can reach bytes the public cannot. A prefix
#: the rules do not name falls to the catch-all `allow read, write: if false`, so this is
#: closed to clients without a rules change — and a rules test asserts that, because "closed
#: because no rule mentions it" is exactly the kind of claim that quietly stops being true.
GATEWAY_PREFIX = "gateway-media"

#: The ceiling for a file fetched over a link, which is **not** the Files API's 2 GB.
#:
#: Checked here rather than discovered inside a paid job. The height cap above keeps a normal
#: video far under it; a video that still exceeds it is one this path cannot serve.
MAX_GATEWAY_BYTES = 1024**3

#: Content types this path will send, which is **narrower than the Files API accepts**.
#:
#: - **`.mov` and `.avi` are left out on purpose.** Their standard types are
#:   `video/quicktime` and `video/x-msvideo`, neither of which is the subtype the contract
#:   lists. Sending a guess would be a refusal at fetch time, inside a paid job. Raised with
#:   the gateway's owner rather than guessed at.
#: - **`.mkv` is not in the contract's list at all**, standard spelling or otherwise.
#: - **Audio types are not in the list either**, which is what makes an audio-only upload
#:   unservable here; `gateway_can_serve` is the check, and the caller stays on Gemini.
#:
#: In practice this costs nothing: the 720p cap means yt-dlp returns mp4 or webm.
_CONTENT_TYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mpeg": "video/mpeg",
    ".mpg": "video/mpeg",
}

#: Types the contract names but that are not sent, with the reason, so the refusal can say it.
_WITHHELD = {
    ".mov": "the contract lists 'mov' but the standard type is video/quicktime",
    ".avi": "the contract lists 'avi' but the standard type is video/x-msvideo",
    ".wmv": "the contract lists 'wmv' but the standard type is video/x-ms-wmv",
    ".flv": "the contract lists 'x-flv'; which spelling is read is not settled",
    ".3gp": "the contract lists '3gpp'; which spelling is read is not settled",
}


def gateway_can_serve(media: Path, audio_only: bool = False) -> tuple[bool, str]:
    """Whether this file can go through the gateway at all, and why not when it cannot.

    A gate rather than an exception, because the answer is "stay on Gemini", not "fail the
    run": Arm A-prime exists to be the fallback, and a fallback that refuses a file the
    Files API would have taken is a worse outcome than a Gemini call.
    """
    if audio_only:
        return False, (
            "an audio-only upload has no type in the contract's list, which is video "
            "containers only"
        )
    suffix = media.suffix.lower()
    if suffix in _CONTENT_TYPES:
        return True, ""
    if suffix in _WITHHELD:
        return False, f"{suffix} is not sent: {_WITHHELD[suffix]}"
    return False, f"{suffix or 'a file with no extension'} is not a type the contract names"


def content_type_for(media: Path) -> str:
    """The container's content type, or a refusal naming it.

    Guessing for an unknown extension would hand the gateway an object whose type contradicts
    the contract's list, and the failure would arrive at fetch time inside a paid job.
    """
    found = _CONTENT_TYPES.get(media.suffix.lower())
    if not found:
        raise GeminiFileError(gateway_can_serve(media)[1], "invalid_input")
    return found


def gateway_object_path(video_id: str, run_id: str, media: Path) -> str:
    return f"{GATEWAY_PREFIX}/{video_id}/{run_id}{media.suffix.lower()}"


def upload_for_gateway(
    media: Path, storage: Any, video_id: str, run_id: str, hours: int = 6
) -> tuple[str, str, str]:
    """Put the media in our bucket and return (storage path, signed GET URL, content type).

    Six hours: a signed URL cannot be extended once issued, and a longer one costs nothing.
    """

    size = media.stat().st_size
    if size <= 0:
        raise GeminiFileError("the downloaded media is empty", "invalid_input")
    if size > MAX_GATEWAY_BYTES:
        raise GeminiFileError(
            f"the media is {size / 1024**3:.2f} GiB, over the 1 GiB a linked file may be "
            "(the Files API's 2 GB does not apply to this path)",
            "invalid_input",
        )
    content_type = content_type_for(media)
    path = gateway_object_path(video_id, run_id, media)
    storage.upload_file(media, path, content_type)
    log.info("uploaded %s (%.1f MB) for the gateway", path, size / 1024**2)
    return path, storage.signed_url(path, hours=hours), content_type
