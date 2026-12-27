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

from . import router as r
from .bloomwinnow import request_id
from .bloomwinnow_video import (
    MAX_CAP_USD,
    WEB_MAX_BYTES,
    WEB_MAX_SECONDS,
)
from .log import get
from .render import SCHEMA_DIR, load_schema
from .router import PLUMBING_REASONS, RouterError, transcript_lines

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
    #: **same 545 transcript words** over the same span, for $0 either way. It also makes the
    #: window clock-bound rather than byte-bound -- an hour at 0.99 Mbps is 446 MB, over the
    #: 419 MB seat cap, so 720p can never use a full hour on a video like that one.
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

    #: `attempts` defaults to 1, so no existing caller's behaviour changes. The eyes path
    #: passes more, because there a failed download is not an error anybody sees: it is caught,
    #: logged, and the window is asked of the **paid** channel instead. A one-in-three transient
    #: 403 therefore costs about $0.21 an eyes window and shows up only as a log line -- which
    #: is exactly what happened on the first on-sub run.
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


#: How long a gateway file analysis is waited out in all, and how long each read holds.
#:
#: **Above bloomwinnow's own 45-minute stop, not equal to it.** They stop a job at 45 minutes
#: and say why; this was 2700 s — the same instant — so the two raced, and when ours won the
#: run recorded "the analysis did not finish inside 2700s" in place of the typed reason that
#: was about to arrive. Giving up before the service does throws away the only account of
#: what went wrong. 3000 s matches the eyes path's deadline, which already had this right.
#:
#: The create is never repeated, only the free read.
GATEWAY_TOTAL_SECONDS = 3000
GATEWAY_POLL_SECONDS = 45

#: bloomwinnow's own stop, for the tests that pin ours above it. Not a knob: changing this
#: does not change their behaviour, it only breaks the comparison.
BLOOMWINNOW_JOB_STOP_SECONDS = 45 * 60

#: Where a file handed to bloomwinnow lives while the job reads it.
#:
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
#: §15.20 takes "mp4, mpeg, mpg, mov, avi, x-flv, webm, wmv or 3gpp", and names the type as a
#: subtype rather than a full content type. Only three of those have a spelling that is both
#: standard and unambiguous, so only those three are sent:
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

    Six hours, against the "an hour or more" §15.19 D asks for as a *minimum*. The margin is
    not politeness: **an expired link does not fail, it pays.** A fetch of our link that
    fails is `refused`/`bad_file`, and a refusal "goes on to the next channel if the list has
    one" — so on `["web","api"]` a lapsed signature buys a paid Gemini call, silently, on a
    route whose whole purpose is not to. A signed URL cannot be extended once issued, and
    re-signing costs nothing, so the only cheap mistake is the generous one.

    bloomwinnow reached the same conclusion from the other side: §15.19 D forbids `urgency:
    batch` with signed image links outright, because "a held ask would keep the signed links
    in a document for hours, and they may lapse before it starts". Video on `web` *defaults*
    to batch, so that protection does not apply here and this TTL stands in for it.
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


def analyze_via_gateway(
    gateway: Any,
    arm: GeminiFileArm,
    signed_url: str,
    content_type: str,
    duration_seconds: float,
    video_id: str,
    run_id: str,
    channel: list[str] | None = None,
    transcript: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One analysis of an uploaded file, through bloomwinnow.

    The spec is the same as the URL path's in every respect that costs money or changes the
    answer: same prompt, same schema, same low media resolution, same deterministic
    `requestId`. The only differences are where the bytes come from and how the cap is set.

    **There is no free measurement here.** The gateway measures a file inside the job, so
    `measure: true` is not available and the pre-flight number has to be ours. That makes our
    own estimate the first gate and the gateway's in-job `over_cap` the second — a worse
    arrangement than the URL path's two independent measurements, and the reason the cap is
    set at twice our estimate rather than trimmed to it.
    """
    estimate = estimate_cost_usd(duration_seconds)
    cap = min(MAX_CAP_USD, max(0.5, estimate * 2))
    router = r.as_router(gateway, "video")
    placement, spend = r.from_channels(channel, cap)

    #: `["web","api"]` when the caller decided a subscription seat could take this file, else
    #: nothing — and nothing means `api`, which is every job before `VIDEO_SUB`. The cap is
    #: set either way: §15.20 lets `api` appear in a list only with one, and the paid leg of
    #: a two-channel ask is the same paid call it would have been alone.
    #:
    #: `urgency` is not sent. Left out, a web-first video ask is `batch`, which is what a
    #: report chunk wants: an away bridge is waited for, not passed over to the paid call.
    job = router.ask(
        r.Ask(
            prompt=f"{arm.system_instruction()}\n\n{arm.prompt['user']}",
            need=_ANALYSIS_NEED,
            spend=spend,
            request_id=request_id("file", video_id, run_id),
            #: `mime` is a field §15.20 names, beside the content type on the object itself.
            #: Both are set: the contract reads the type "from the content type or
            #: `video.mime`", and an object whose two statements of type disagree is a refusal
            #: waiting to happen.
            media=r.Media(
                kind=r.MODALITY_VIDEO,
                url=signed_url,
                resolution="low",
                processing="static",
                mime=content_type,
                #: No window on this path, so every line of the transcript is the window's.
                #: Sent because most subscription seats cannot hear: a frames seat never
                #: does, and of today's file seats only gemini's chat does. Without it the
                #: seat is told there is no sound and not to guess, and the report is made
                #: from pictures alone.
                transcript=transcript_lines(transcript),
            ),
            output_schema=load_schema("analysis"),
            placement=placement,
        )
    )
    return finish_gateway_job(router, job, estimate)


#: What a file analysis needs: the video and the prompt in, the analysis schema's JSON out.
_ANALYSIS_NEED = r.Need(
    modalities_in=(r.MODALITY_TEXT, r.MODALITY_VIDEO), modality_out=r.OUT_JSON
)


class GeminiFileHeld(RuntimeError):
    """The gateway refused on spend. Held work, not a failure."""

    def __init__(self, message: str, reason: str, until: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.until = until


def finish_gateway_job(gateway: Any, job: Any, estimate: float) -> dict[str, Any]:
    """Wait a long job out, then map it to what the URL path returns.

    Polling rather than one long wait: a video job may run 45 minutes and no single call
    holds that long. The read is the only thing repeated — **the create never is** — and a
    read is free.
    """
    router = r.as_router(gateway, "video")
    job = r.as_answer(job)
    deadline = time.monotonic() + GATEWAY_TOTAL_SECONDS
    while not job.finished and time.monotonic() < deadline:
        if not job.handle:
            break
        job = router.read(job, GATEWAY_POLL_SECONDS)

    if job.refusal_kind in r.CONTENT_REFUSALS:
        raise GeminiFileError(
            f"the model declined this video ({job.refusal_kind})", "content_blocked"
        )
    if job.held:
        #: No reset time: unlike the text client's `TextAnswer`, `VideoJob` does not carry
        #: one, so a held video job is paused without an `until`. The sweep is on a clock
        #: and does not need it; recording the asymmetry rather than inventing a field.
        raise GeminiFileHeld(
            f"the owner's inference capacity is out ({job.reason})", job.reason or ""
        )
    #: Any other refusal, said in the gateway's own words.
    #:
    #: Before this, a refusal the held check did not match fell through to the two cases below
    #: and was reported as "the gateway returned no output" — a job refused for `no_key` was
    #: recorded as having said nothing, when it had said exactly why. The reason is carried as
    #: a field as well as in the message, because the caller's test for whether to fall back to
    #: the direct path has to be `reason == "no_key"` and not a substring search.
    if job.declined:
        reason = job.reason or "no reason given"
        raise RouterError(
            f"bloomwinnow refused the ask: {reason}",
            reason=job.reason,
            #: Carried, not dropped. A `file_refused` of kind `size` is the one refusal a
            #: caller can answer -- ask again, shorter -- and the windowed path decides that
            #: from the kind rather than by searching the message for the word.
            refusal_kind=job.refusal_kind,
            refusal_detail=job.refusal_detail,
        )
    #: **A failed job, in its own words too.**
    #:
    #: The same bug as the refusal above, one status along: a `failed` job is finished and has
    #: no answer, so it fell to "the gateway returned no output" below -- when it had said
    #: exactly what went wrong. `link_unreadable` arrives this way when the fault is transient
    #: (§15.20 5e31189: a 408, 429 or 5xx from the link, or no fetch at all), and that one is
    #: ours to fix, so reporting it as silence would hide our own expired link.
    #:
    #: `retryable` is carried in the words because the contract makes it the difference
    #: between "sign a fresh link" and "ask again".
    if job.status == r.STATUS_FAILED:
        reason = job.reason or "no reason given"
        retry = "" if job.retryable is None else f", retryable={str(job.retryable).lower()}"
        raise RouterError(
            f"bloomwinnow failed the ask: {reason}{retry}: {job.error or 'no detail'}",
            reason=job.reason,
            refusal_kind=job.refusal_kind,
            refusal_detail=job.refusal_detail,
        )
    if not job.finished:
        raise GeminiFileError(
            f"the analysis did not finish inside {GATEWAY_TOTAL_SECONDS}s", "timeout"
        )
    if not job.answer:
        raise GeminiFileError("the gateway returned no output", "invalid_output")

    if job.schema_failure_final:
        shape = job.reply_shape or "unknown"
        raise GeminiFileError(
            f"the seat's reply did not fit the schema ({shape}); "
            f"not retried on the paid channel: {(job.raw_reply or '')[:200]}",
            "invalid_output",
        )

    try:
        parsed = json.loads(_strip_fence(job.answer))
    except json.JSONDecodeError as error:
        raise GeminiFileError(
            f"the gateway returned invalid JSON: {error}", "invalid_output"
        ) from error

    usage = job.usage or {}
    #: Tool-use folds into input and thinking into output, as everywhere else on this path.
    #: A static file ask does no tool use, so the fold is a no-op here — it is written the
    #: same way so that a later switch to agentic does not silently start under-reporting.
    inputs = int(usage.get("inputTokens") or 0) + int(usage.get("toolUseTokens") or 0)
    outputs = int(usage.get("outputTokens") or 0) + int(usage.get("thoughtTokens") or 0)
    return {
        "analysis": parsed,
        "input_tokens": inputs,
        "output_tokens": outputs,
        "cost_usd": job.cost_usd,
        "estimated_cost_usd": estimate,
        #: None for a web job, because `costUsd` is 0 there and `0 / estimate` is a ratio of
        #: zero — which reads as a call that cost nothing against an estimate that expected
        #: something, i.e. as a spectacular saving, rather than as "this question does not
        #: apply to a subscription seat". The guard is the falsy `job.cost_usd`.
        "ratio": (job.cost_usd / estimate) if (job.cost_usd and estimate) else None,
        #: The route the answer actually came by, and the evidence for it. Read from
        #: `answeredBy`, never from the channel we asked for.
        "route": job.route,
        "answered_by": job.answered_by.channel,
        #: Which key paid, if any. Parsed already; carried here because the cap rule needs it
        #: and a cost of 0 beside a payment row is not a free answer.
        #: **bloomwinnow's own job id.** Held in hand here and, until now, written nowhere:
        #: not on the run, not in the daemon log. It is the only link between our record of a
        #: run and theirs, and the first time it was wanted -- to confirm a free answer had no
        #: payment row behind it -- it had to be reconstructed from the deterministic
        #: `request_id` instead.
        "gateway_job_id": job.handle,
        "payment": job.payment,
        #: Decided from the job rather than re-derived from these fields by the caller: the
        #: rule is "all three agree", and a caller reconstructing it from a dict is where a
        #: missing field quietly becomes a free answer.
        "answered_free": job.free,
        "fell_over": job.fell_over,
        "passed_over": job.passed_over,
        "seat": job.seat,
        "saw": job.saw,
        "ignored": job.ignored,
        #: What the answer was actually made from, which a report should be able to say.
        #: `fps` here is the rate the sheets used, never the rate we asked for — a video
        #: ask's `fps` is ignored on a subscription seat.
        "way": job.way,
        "fps": job.fps,
        "frames": job.frames,
        "sheets": job.sheets,
        "heard": job.heard,
    }


def _strip_fence(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        body = stripped.split("\n", 1)[-1]
        return body.rsplit("```", 1)[0].strip()
    return stripped


#: How much a seat route must save, per hour of video, to be worth taking at all.
#:
#: **The guard exists because egress can exceed the saving.** The seat route uploads the media
#: to GCS and the gateway reads it back over the internet; on a high-bitrate long video that
#: read costs more than the Gemini call it avoids. Below this margin the run takes Arm A at
#: today's price, having spent nothing -- the download is free ingress, so the guard runs after
#: the download and before the upload or any ask, where "this loses money" is still avoidable.
#:
#: A margin rather than zero: a route that saves a cent an hour is not worth a download, a
#: multi-chunk walk and a longer wall time.
SEAT_MIN_SAVING_USD_PER_HOUR = 0.10

#: The fraction of a seat's byte cap a planned window may use.
#:
#: A stream copy is not perfectly uniform -- it starts at a keyframe and carries whatever
#: bitrate that stretch happens to have -- so a window planned to exactly 400 MB can come back
#: over it. A refused cut is free and says "ask for a shorter one", but it costs a round trip,
#: and the shrink-once rule then spends the only retry the plan has.
SEAT_WINDOW_HEADROOM = 0.9


def _gcs_pricing() -> dict[str, Any]:
    """The egress rate, from the same emitted contract as the Gemini rates."""
    path = SCHEMA_DIR / "pricing.json"
    if not path.is_file():
        raise GeminiFileError(
            f"{path} is missing; run `pnpm --filter @vid2lang/shared schema` to emit it"
        )
    data = json.loads(path.read_text(encoding="utf-8"))
    gcs = data.get("gcs")
    if not isinstance(gcs, dict) or "usdPerGigabyteEgress" not in gcs:
        raise GeminiFileError(
            f"{path} has no gcs.usdPerGigabyteEgress; re-emit it from packages/shared"
        )
    return gcs


def egress_usd(size_bytes: int) -> float:
    """What it costs to get this video out to the mini that answers on a seat, once.

    **Not our bucket's bill.** bloomwinnow's Cloud Function, in us-central1, reads our links
    by byte range and writes each cut to its own us-central1 outbox; the mini downloads from
    there. Our bucket is US multi-region, so our leg is Google-to-Google and normally free,
    and the ~$0.12/GB falls on the **outbox-to-mini leg, on bloomwinnow's project**.

    It is counted here because it is still the owner's money and the route is only worth taking
    if it saves more than it costs. It is **not** counted anywhere else: it never
    enters a run's `usage` and is never charged against the $25 cap, which bounds inference
    vid2lang is billed for and can measure. `test_egress_is_not_vid2lang_spend` pins that.

    **Once, not once per chunk.** §15.20 cuts a window with ffmpeg byte ranges -- "the object
    is not downloaded whole" -- so the chunks of a run between them move about one file's
    worth. The keyframe overlap at each seam and ffmpeg's index reads are on top, and a
    non-faststart mp4 (index at the end) pays more of the latter; neither is modelled here,
    which makes this figure a floor rather than a ceiling.
    """
    return max(0, size_bytes) / 1_000_000_000 * _gcs_pricing()["usdPerGigabyteEgress"]


def paid_cost_usd(chunk_count: int, total_seconds: float) -> float:
    """What Gemini charges to analyse `total_seconds` split into `chunk_count` asks.

    The video tokens do not depend on the split -- the chunks partition the same seconds -- so
    the only thing a chunk count changes is the per-ask overhead: the prompt, and the assumed
    output. That is why a seat plan can cost more than today's paid plan even when every chunk
    falls to the paid call, and why a run-wide failure re-plans rather than paying per seat
    chunk.
    """
    p = _pricing()
    chunks = max(1, chunk_count)
    seconds = max(0.0, total_seconds)
    tokens_in = chunks * p["promptTokens"] + seconds * (
        p["videoTokensPerSecond"] + p["audioTokensPerSecond"]
    )
    tokens_out = chunks * p["assumedOutputTokens"]
    return (
        tokens_in * p["usdPerMillionInput"] + tokens_out * p["usdPerMillionOutput"]
    ) / 1_000_000


def seat_span_seconds(size_bytes: int, duration_seconds: float) -> int:
    """The longest window a seat will take of THIS file, in seconds.

    Two caps, and which one binds depends on the bitrate:

    - **Duration**: §15.20 refuses "a window longer than `videoSeconds`" at the request.
    - **Bytes**: a file over the size cap is refused "unless a window is asked for: then the
      window is what must fit". So a 400 MB cap on an hour-long window IS a bitrate cap of
      about 0.93 Mbps, and above that the bytes decide the span, not the clock.

    Computed from the real downloaded file rather than an estimate, because by this point the
    worker has it. Fixed at the duration cap, every video above ~0.93 Mbps would fail its first
    ask on size.

    **From the file, never from the format table.** A 2026-12-16 comparison found yt-dlp's
    `tbr` badly wrong for the content whose text matters most: an 88-minute slide-and-code talk
    advertised 1,484 k on one 720p stream while the stream the selector actually takes was
    152 MB for the whole video — 0.23 Mbps. Slide video encodes far below its nominal rate
    because almost nothing moves. A span planned from `tbr` would have cut that video into
    needlessly short windows; planned from its bytes it is two.
    """
    if duration_seconds <= 0:
        return WEB_MAX_SECONDS
    bytes_per_second = max(1.0, size_bytes / duration_seconds)
    by_bytes = int(WEB_MAX_BYTES * SEAT_WINDOW_HEADROOM / bytes_per_second)
    #: At least a minute: a span shorter than that is not a window, it is a thumbnail, and the
    #: caller is better served by the guard below refusing the route outright.
    return max(60, min(WEB_MAX_SECONDS, by_bytes))


def plan_seat_chunks(size_bytes: int, duration_seconds: float) -> list[tuple[float, float]]:
    """The windows a seat route would ask for, in order, covering the whole video.

    Contiguous, with **no deliberate overlap**: a stream copy already begins at the keyframe at
    or before the asked start, so every chunk after the first overlaps its predecessor by up to
    a keyframe interval already. Adding more would pay twice for those seconds and duplicate
    what the seat describes.
    """
    span = seat_span_seconds(size_bytes, duration_seconds)
    spans: list[tuple[float, float]] = []
    start = 0.0
    while start < duration_seconds:
        spans.append((start, min(float(duration_seconds), start + span)))
        start += span
    return spans or [(0.0, float(max(0.0, duration_seconds)))]


def seats_would_save(size_bytes: int, duration_seconds: float) -> tuple[bool, str]:
    """Whether a seat route saves enough on this file to be worth taking.

    Returns the reason when it does not, for `reportRouteWhy`, so a run that skipped the seats
    says which bitrate decided it rather than looking like a routing bug.

    The comparison is the whole saving (what Gemini would charge for every chunk) against the
    egress that taking the seats adds -- on bloomwinnow's outbox leg, not our bucket, but the
    same person's bill -- per hour of video, so the threshold means the same thing on a
    70-minute video and a six-hour one.
    """
    if duration_seconds <= 0:
        return True, ""
    chunks = len(plan_seat_chunks(size_bytes, duration_seconds))
    net = paid_cost_usd(chunks, duration_seconds) - egress_usd(size_bytes)
    per_hour = net / (duration_seconds / 3600.0)
    if per_hour < SEAT_MIN_SAVING_USD_PER_HOUR:
        mbps = size_bytes * 8 / max(1.0, duration_seconds) / 1_000_000
        return False, (
            f"bitrate {mbps:.2f} Mbps: seats would not save "
            f"(${per_hour:.3f} an hour against a ${SEAT_MIN_SAVING_USD_PER_HOUR:.2f} margin)"
        )
    return True, ""


FILE_REFUSAL_KINDS = ("size", "type", "count", "fetch", "hash", "site")

#: How much to shrink a window whose cut came back over the seat's byte cap.
#:
#: One shrink, then the window is paid for. A loop that kept shrinking would turn one
#: mis-estimate into a walk down to the 60-second floor, each step another staging cycle and
#: another turn of the owner's seat.
SEAT_SHRINK_TO = 0.6


class SeatPlanAbandoned(RuntimeError):
    """The seat plan cannot continue, and the rest of the run must not be paid for here.

    Raised for the run-wide failures, never for one window's bad luck: the gateway cannot pay
    Google at all (`no_key`, `key_unusable`), or a second cut came back too big, which means
    the size arithmetic is wrong rather than unlucky.

    **A long video must not fall back to one windowless paid ask.** Three hours is about
    1.1 M input tokens against a 940 K budget, so the ask that replaced the seat plan would be
    refused by Gemini after the download. The caller fails the run instead, which routes it to
    `functions-url` — Arm A, which chunks properly — at today's price.
    """

    def __init__(self, message: str, reason: str, done: int, planned: int) -> None:
        super().__init__(message)
        self.reason = reason
        self.done = done
        self.planned = planned


def _window_refusal_kind(error: RouterError) -> str | None:
    """`size`, `type`, `count`… from a `file_refused`, or None if it was not one."""
    if error.reason != "file_refused":
        return None
    for stated in (error.refusal_kind, error.refusal_detail):
        if not isinstance(stated, str):
            continue
        for kind in FILE_REFUSAL_KINDS:
            if kind in stated.lower():
                return kind

    #: **Defaulting to `size` is the safe direction, not a guess dressed up as one.** The only
    #: kind a window plan can answer is `size`; for `type` or `count` the shrink is wasted, the
    #: second refusal abandons the plan, and the run goes to Arm A at today's price. That costs
    #: one free round trip. Defaulting the other way would pay for the window instead.
    return "size"


def analyze_windows_via_gateway(
    gateway: Any,
    arm: GeminiFileArm,
    uri: Any,
    content_type: str,
    windows: list[tuple[float, float]],
    video_id: str,
    run_id: str,
    *,
    size_bytes: int,
    duration_seconds: float,
    transcript: dict[str, Any] | None = None,
    on_window: Any = None,
) -> list[dict[str, Any]]:
    """Ask a subscription seat about a long video one window at a time.

    Returns one record per window, in order, each `{"start", "end", "outcome", "why_paid"}`.
    An `outcome` of `None` with a `why_paid` is a window the seat would not take and that the
    **caller** must pay for; this function never makes a paid call itself.

    **Every ask here is `["web", "cli"]` — the subscription channels, and never `api`.**

    Dropping `api` is the correction this path turned on. §15.20: a `file_refused` of kind
    `size` "goes on to the next channel if the list has one" — so on `["web", "api"]` a
    window whose cut came back too big does not come back refused at all, it comes back
    *answered, by the paid API*. The shrink-and-retry below would never see it, and a plan
    that budgeted one free run would quietly buy several paid ones.

    **Keeping `cli` is just as load-bearing, and leaving it out broke a standing rule.**
    When Google refuses a window on content grounds the ask is meant to reach the
    non-Google contact-sheet seats — codex, opencode, then claude-code — and those are
    `cli` seats. On `web` alone a content-blocked window skips every one of them and we pay
    for it. The same goes for an over-size cut the file seats refuse: on `cli` it falls to
    frames, still free, rather than to our paid call.

    So a size refusal only reaches the shrink below when **no** subscription seat would
    take the window by any way. That is the right order — a free frames answer beats a paid
    file answer — and `way` is recorded per window, so the frames caution renders for the
    windows that were answered that way and no others.

    `uri` is re-minted per window when it is callable, exactly as `eyes.run` does and for the
    same reason: a signed link lasts 6 hours and cannot be extended, while windows run one
    after another and each may poll for 50 minutes. A lapsed signature does not fail, it reads
    as `bad_file` — and on any list with `api` in it that pays.
    """
    results: list[dict[str, Any]] = []
    router = r.as_router(gateway, "video")
    #: Offered to the sites then the programs, in that order, and **never the paid call**: see
    #: the docstring. Held as a placement here so the `channel` it becomes is the backend's
    #: business and the "no paid leg" rule is one `allow_paid=False` rather than a list.
    placement = r.Placement((r.SURFACE_SITE, r.SURFACE_PROGRAM))
    pending = list(windows)
    planned = len(pending)
    shrunk = False
    index = 0

    while pending:
        start, end = pending.pop(0)
        window_uri = uri() if callable(uri) else uri
        estimate = estimate_cost_usd(max(0.0, end - start))

        try:
            job = router.ask(
                r.Ask(
                    prompt=f"{arm.system_instruction()}\n\n{arm.prompt['user']}",
                    need=_ANALYSIS_NEED,
                    spend=r.Spend(
                        allow_paid=False, ceiling_usd=min(MAX_CAP_USD, max(0.5, estimate * 2))
                    ),
                    #: The window's own index, so a repeat of one window rejoins its own job
                    #: and not the first window's. `request_id` truncates at 128 characters,
                    #: which a signed URL would blow on its own: hence the ids, never the link.
                    request_id=request_id("file", video_id, run_id, index),
                    #: The window goes **through** the media description, not onto a dict
                    #: afterwards: the backend builds the object with the function that holds
                    #: the invariants §15.20 would otherwise charge us to learn, including that
                    #: a window longer than `videoSeconds` is refused at the request.
                    media=r.Media(
                        kind=r.MODALITY_VIDEO,
                        url=window_uri,
                        start_s=start,
                        end_s=end,
                        resolution="low",
                        processing="static",
                        mime=content_type,
                        #: This window's lines only. The seat is told where its clip sits and
                        #: answers in the original's timeline, so the words have to match the
                        #: same stretch.
                        transcript=transcript_lines(transcript, start, end),
                    ),
                    output_schema=load_schema("analysis"),
                    placement=placement,
                )
            )
            outcome = finish_gateway_job(router, job, estimate)
        except GeminiFileHeld:
            #: A ceiling, not a verdict: nothing was spent and the whole run is paused for the
            #: sweep. Raised on through, because pressing on would ask again into the same
            #: ceiling, window after window.
            raise
        except RouterError as error:
            if error.reason in PLUMBING_REASONS:
                raise SeatPlanAbandoned(
                    f"the gateway cannot pay Google ({error.reason})",
                    error.reason or "plumbing",
                    len(results),
                    planned,
                ) from error

            kind = _window_refusal_kind(error)
            #: Reached only when no subscription seat would take this window by any way:
            #: `cli` is in the list, so a cut the file seats refuse has already had its
            #: chance at a free frames answer before it arrives here.
            if kind == "size":
                if shrunk:
                    raise SeatPlanAbandoned(
                        "a second cut came back over the seat's size cap, so the window "
                        "arithmetic is wrong rather than unlucky",
                        "size_twice",
                        len(results),
                        planned,
                    ) from error
                #: Shrink once, and re-plan **only what is left**: the windows already
                #: answered stand, and re-planning them would ask for them twice.
                shrunk = True
                planned_span = seat_span_seconds(size_bytes, duration_seconds)
                span = max(60, int(planned_span * SEAT_SHRINK_TO))
                pending = _windows_from(start, duration_seconds, span)
                log.info(
                    "seat window %.0f-%.0f refused on size; shrinking the span to %ds",
                    start,
                    end,
                    span,
                )
                continue

            #: Every other refusal is this window's own: no seat free, a content block, a
            #: seat error. The caller pays for this window and the walk goes on, because the
            #: next window may well be taken.
            log.info("seat window %.0f-%.0f not taken: %s", start, end, error)
            results.append(
                {"start": start, "end": end, "outcome": None, "why_paid": str(error)}
            )
            index += 1
            continue

        results.append({"start": start, "end": end, "outcome": outcome, "why_paid": None})
        if on_window is not None:
            on_window(results[-1])
        index += 1

    return results


def _windows_from(start: float, duration_seconds: float, span: int) -> list[tuple[float, float]]:
    """The windows covering `start`..end at this span."""
    spans: list[tuple[float, float]] = []
    at = start
    while at < duration_seconds:
        spans.append((at, min(float(duration_seconds), at + span)))
        at += span
    return spans


def analyze_window_paid(
    gateway: Any,
    arm: GeminiFileArm,
    uri: Any,
    content_type: str,
    start: float,
    end: float,
    video_id: str,
    run_id: str,
    index: int,
    transcript: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Pay for one window a subscription seat would not take.

    Separate from `analyze_windows_via_gateway` on purpose: that function reports what needs
    paying for and never pays, so the decision and its cost sit in one place the cap can see.

    The window goes to the paid channel the same way it went to the seat -- §15.20 is explicit
    that a window works on every channel and that "an answer's times are the original's" --
    so no clip is cut and nothing is uploaded a second time. `channel=["api"]`, alone and
    last, which is the only shape §15.20 accepts for a paid leg, and always with a cap.

    **No transcript.** §15.20 refuses a transcript on a paid-only ask, because the paid call
    hears the sound itself. The argument is taken and dropped so a caller that passes one for
    symmetry with the seat path is not silently sending it.
    """
    del transcript
    estimate = estimate_cost_usd(max(0.0, end - start))
    router = r.as_router(gateway, "video")
    job = router.ask(
        r.Ask(
            prompt=f"{arm.system_instruction()}\n\n{arm.prompt['user']}",
            need=_ANALYSIS_NEED,
            #: Paid, and **only** paid: a placement of nothing with the paid call allowed.
            #: That is not the same request as no placement at all (the backend's default),
            #: and this is the one §15.20 accepts for a paid leg, always with a cap.
            spend=r.Spend(allow_paid=True, ceiling_usd=min(MAX_CAP_USD, max(0.5, estimate * 2))),
            #: `paid` in the id, so a paid window's job is its own and a later free retry of
            #: the same window cannot rejoin it.
            request_id=request_id("file", video_id, run_id, index, "paid"),
            media=r.Media(
                kind=r.MODALITY_VIDEO,
                url=uri() if callable(uri) else uri,
                start_s=start,
                end_s=end,
                resolution="low",
                processing="static",
                mime=content_type,
            ),
            output_schema=load_schema("analysis"),
            placement=r.Placement(()),
        )
    )
    return finish_gateway_job(router, job, estimate)
