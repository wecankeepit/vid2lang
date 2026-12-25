"""What the worker actually does with a claimed task.

One function per task type, each taking the task and returning nothing or raising. The
daemon owns claiming, heartbeating, and status; this module owns the work.
"""

from __future__ import annotations

import functools
import shutil
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from google.api_core.exceptions import NotFound
from google.cloud import firestore

from . import (
    aligner_client,
    audio_transcript,
    queue,
    routing,
)
from . import budget as budget_module
from . import eyes as eyes_module
from . import gemini_file as gemini_file_module
from . import media as media_module
from . import motion as motion_module
from . import owner as owner_module
from . import pdf as pdf_module
from . import thumbnail as thumbnail_module
from . import transcript as transcript_module
from . import translate as translate_module
from .config import Config
from .eyes_ledger import EyesLedger, finish_fields, pause_fields
from .log import get
from .queue import Task
from .render import validate_analysis
from .storage import storage_for
from .translate import Translator
from .validation import validate_manual

log = get("tasks")


def publish_interim(video_id: str, config: Config, db: firestore.Client) -> str | None:
    """Fetch the automatic caption track and publish it, without transcribing the audio.

    Split out of the transcript task because doing both together made the interim useless on
    a batch. The worker runs one task at a time and each task includes its audio transcription, so
    the fifteenth video's *interim* was queued behind fourteen transcriptions — hours, on a
    channel of long talks. the owner had four reports carrying no usable transcript at all,
    three of them with an empty Gemini transcript underneath, and they would have stayed that
    way until their turn came round.

    Fetching captions takes about four seconds. There is no reason for it to wait behind
    anything.

    Returns the source published, or None when there was nothing to publish.
    """
    video_ref = db.collection("videos").document(video_id)
    video = video_ref.get().to_dict() or {}
    if video.get("transcriptSource"):
        # Already has something, interim or better. Never overwrite an audio transcript
        # with an automatic one.
        return None

    if media_module.source_for(video_id, video).is_upload:
        # An uploaded file serves no caption tracks, so there is no interim to publish and
        # nothing here to wait for. Skipping is not just an optimisation: without it every
        # upload sends yt-dlp after its own video id, and yt-dlp truncates a 14-character id
        # to 11 and asks YouTube about it — a wasted call and an ERROR line on every sweep,
        # for a video that was never on YouTube.
        return None

    tracks = transcript_module.fetch_tracks(video_id, url=video.get("url") or None)

    # Written before the early return below, not after it. A video with no automatic captions
    # still has a most-replayed graph and still gets a free report, and putting this after
    # the `tracks.auto is None` return would have made the section silently absent for
    # exactly the videos with least else in them — which is the failure that would never have
    # been noticed, because a missing section looks like a video with no graph.
    if tracks.heatmap:
        video_ref.set({"heatmap": tracks.heatmap}, merge=True)

    if tracks.auto is None:
        return None

    validation = validate_manual(
        tracks.manual,
        tracks.auto,
        tracks.duration_seconds,
        tracks.detected_language,
        tracks.declared_language,
    )
    interim = tracks.auto
    interim.validation = validation

    path = storage_for(config).write_transcript(video_id, interim.as_dict())
    video_ref.set(
        {
            "transcriptStatus": "ready",
            "transcriptSource": interim.source,
            "transcriptPath": path,
            "transcriptUpdatedAt": datetime.now(UTC),
            "transcriptValidation": validation.as_dict(),
        },
        merge=True,
    )
    log.info(
        "interim transcript for %s: %s, %d segments",
        video_id,
        interim.source,
        len(interim.segments),
    )
    return interim.source


#: Stored sources that took real work and that the automatic captions must not replace, even
#: briefly, while a retry runs. `gemini_nonverbatim` is not here: replacing it with the captions
#: is the designed path.
STORED_BEATS_INTERIM = frozenset(
    {"youtube_manual", "audio_transcript", "none_no_speech"}
    | {s for s in transcript_module.SOURCES if s.startswith("whisper_")}
)


def keeps_stored_transcript(stored_source: str | None) -> bool:
    """Whether a retry's interim captions must leave the stored transcript alone."""
    return stored_source in STORED_BEATS_INTERIM


#: What a person is told when the cloud worker could not fetch a video's audio. YouTube refuses
#: datacenter addresses often, and "download failed" would leave them nothing to do.
CLOUD_UPLOAD_INSTEAD = (
    "We could not download this video's audio from our servers (YouTube often refuses "
    "downloads from a data centre). Please upload the video file instead and we will "
    "transcribe that."
)


def audio_attempt_token(task: Task) -> str:
    """What makes this task's audio asks its own jobs at the gateway."""
    return f"{task.task_id}-{max(1, task.attempts)}"


def _routed(config: Config, db: Any, task: Task) -> Any:
    """The router this task's user may use, or `None` when they have connected no OpenRouter key."""
    return routing.router_for(
        config, db, uid=task.uid, task_id=task.task_id, run_id=task.run_id
    )


def _router_of(config: Config, db: Any, task: Task) -> Any:
    """`_routed` as the function the deps builders take."""
    return lambda: _routed(config, db, task)


def run_transcript_task(task: Task, config: Config, db: firestore.Client) -> None:
    """Produce the primary transcript for a video and publish it.

    Setting `transcriptStatus` to `ready` is the signal, not a status field for its own sake:
    a Cloud Function watches for that transition and re-renders every report that was written
    against the engine's own paraphrase while this was still pending.
    """
    if not task.video_id:
        raise ValueError("a transcript task with no videoId")

    video_ref = db.collection("videos").document(task.video_id)
    video_ref.set({"transcriptStatus": "pending"}, merge=True)

    settings = _user_settings(db)
    storage = storage_for(config)

    #: A failure is a typed failure. The transcriber is made for every task and CALLED only when
    #: audio is actually transcribed (a captions-only job never reaches it).
    transcriber = audio_transcript.transcriber_for(
        config,
        db,
        storage,
        task.video_id,
        audio_attempt_token(task),
        route=_router_of(config, db, task),
    )

    def publish(result: Any, status: str) -> str:
        path = storage.write_transcript(task.video_id, result.as_dict())
        video_ref.set(
            {
                "transcriptStatus": status,
                "transcriptSource": result.source,
                "transcriptPath": path,
                "transcriptUpdatedAt": datetime.now(UTC),
                "transcriptValidation": (
                    result.validation.as_dict() if result.validation else None
                ),
            },
            merge=True,
        )
        return path

    # The automatic track goes out as soon as it is fetched, before the audio is transcribed.
    # Transcription takes minutes, so on a long video the difference between publishing now and
    # publishing at the end is the difference between a report with words in it and a report
    # with a placeholder for the length of the video. `ready` is what the re-render trigger
    # watches, so the interim publish upgrades the report too, and the final one upgrades it
    # again — the same path a `gemini_nonverbatim` report already takes.
    def on_interim(interim: Any) -> None:
        stored = (video_ref.get().to_dict() or {}).get("transcriptSource")
        if keeps_stored_transcript(stored):
            video_ref.set({"transcriptStatus": "ready"}, merge=True)
            log.info(
                "%s: keeping the stored %s transcript while the retry runs; the captions "
                "are not published over it",
                task.video_id,
                stored,
            )
            return
        publish(interim, "ready")
        log.info(
            "interim transcript for %s: %s, %d segments (audio transcript still to run)",
            task.video_id,
            interim.source,
            len(interim.segments),
        )

    video = video_ref.get().to_dict() or {}
    source = media_module.source_for(task.video_id, video)

    preflight = getattr(transcriber, "ready", None)
    if source.is_upload and callable(preflight):
        preflight()  # no connection, no download of the upload
    if source.is_upload:
        # No caption tracks to weigh, so no interim publish and no validation ladder: the
        # file goes straight to the transcriber. The media is pulled to a temporary directory
        # that is cleaned up whatever happens — an upload may be two gigabytes, and leaving those
        # behind on every run would fill the disk faster than the bucket.
        with tempfile.TemporaryDirectory(prefix="vid2lang-media-") as tmp:
            local = media_module.fetch(source, storage, Path(tmp))
            result = transcript_module.for_upload(
                task.video_id,
                local,
                max_whisper_minutes=settings["whisperMaxMinutes"],
                transcriber=transcriber,
            )
    else:

        def on_rejected(rejected: Any) -> None:
            """Keep a transcript the agreement guard threw away.

            Not for the pipeline — nothing reads this path. It exists because a guard that
            discards its input destroys the only evidence of whether it was right to. That
            is not hypothetical: `f8gJH7nmCKI` was rejected at 0.63 by a comparator that
            could not see Greek at all, and the transcript that would settle whether it was a
            true or a false rejection is simply gone.

            **`transcripts-rejected/` is unreadable to every signed-in user, deliberately.**
            `storage.rules` has no `match` for it, so it falls through to the catch-all
            `allow read, write: if false` and only the service account can touch it — the
            worker writes here through the admin SDK, which rules do not apply to. That is
            the right exposure for output a guard judged unfit to publish, and it is **not an
            oversight to be tidied up later**: a read rule here would put a transcript the
            pipeline rejected in front of readers as though it were a transcript. If it ever
            needs to be looked at, fetch it with the service account.
            """
            path = storage.write_json(
                f"transcripts-rejected/{task.video_id}.json", rejected.as_dict()
            )
            log.info(
                "%s: agreement guard rejected the transcript; kept it at %s",
                task.video_id,
                path,
            )

        for_video = functools.partial(
            transcript_module.for_video,
            task.video_id,
            max_whisper_minutes=settings["whisperMaxMinutes"],
            on_interim=on_interim,
            on_rejected=on_rejected,
            # Set by a free job that did not ask for the audio to be transcribed.
            captions_only=bool(task.payload.get("captionsOnly")),
            url=video.get("url") or None,
            transcriber=transcriber,
        )
        try:
            result = for_video()
        except transcript_module.AudioDownloadFailed as failed:
            if not getattr(config, "cloud", False):
                raise
            raise transcript_module.AudioDownloadFailed(
                failed.reason, CLOUD_UPLOAD_INSTEAD
            ) from failed
    _attach_translation(result, config, settings["reportLanguage"], task.video_id, db, task)
    publish(result, "ready")
    log.info(
        "transcript ready for %s: %s, %d segments, %d characters",
        task.video_id,
        result.source,
        len(result.segments),
        result.characters,
    )


def _attach_translation(
    result: Any,
    config: Config,
    target: str,
    video_id: str | None = None,
    db: Any = None,
    task: Task | None = None,
) -> None:
    """Translate the finished transcript into the reader's language, when it is not already.

    Only the final transcript, never the interim one: the auto-caption track published while
    the transcription runs is about to be replaced, and paying to translate words that will not
    be in the report is paying twice for one video.

    A failure here is a missing section, not a failed transcript. The transcript is the
    deliverable and it is already correct; losing it because a translation call timed out
    would trade the thing that matters for the thing that is nice to have.
    """
    gateway = _routed(config, db, task) if task is not None else None
    if gateway is None and not config.gemini_api_key:
        log.debug("no Gemini key configured; skipping translation")
        return
    if gateway is None and task is not None and not routing.is_owners_task(db, task.uid):
        # Someone else's task with nothing of theirs to ask: the direct Gemini call below is the
        # owner's own key, and it is not theirs to spend.
        log.info("no inference connection for %s's translation; skipping it", task.uid)
        return
    try:
        translation = Translator(
            config.gemini_api_key or "", target=target, gateway=gateway
        ).translate(result.segments, result.language)
    except Exception:  # noqa: BLE001 - a translation must never cost us the transcript
        log.warning("translation failed; publishing the transcript without one", exc_info=True)
        return
    if translation is None:
        return
    if translation.deferred:
        # The gateway held it. The transcript is still the deliverable and still correct, so it
        # publishes without a translation rather than with a shredded one; the next run picks
        # the translation up. Nothing is written to spend: nothing was spent.
        log.info("translation deferred: %s", translation.note)
        return
    result.translation = translation.as_dict()
    log.info(
        "translation attached: %d segments, $%.4f",
        len(translation.segments),
        translation.cost_usd,
    )
    _record_translation_spend(video_id, db, translation)


def _record_translation_spend(video_id: str | None, db: Any, translation: Any) -> None:
    """Write the translation's cost where the monthly cap can see it.

    **The cap was blind to this money.** It is summed from `runs` documents carrying
    `usage.estimatedCostUsd`, and translation wrote no run at all — it logged a figure and
    dropped it. So every transcript translated all year spent against a Gemini cap that could
    neither count it nor stop it, and `over_budget` was a state the API could never report
    because nothing could reach it.

    This records the spend. It deliberately does **not** gate on it: a translation refused at
    the cap is a change to what every report in the app contains, which is the owner's decision
    and not one to make inside a captions endpoint. Recording first means that when the
    decision is taken, the number it is taken against is real.

    `stage: "done"` because the money is already spent by the time this runs — the cap counts
    billed stages, and a translation that has returned has been paid for.

    **Why no existing reader mistakes one of these for an analysis.** Checked rather than
    assumed, and written down because the next person to add a `runs` reader will not think
    to ask:

      - `onRunCreated` fires on it, and `claimRun` only claims runs that are `queued`,
        `deferred` or `paused`. A run created as `done` dispatches nothing.
      - The web app queries runs by `jobId`. These have none, so they never appear.
      - Report rendering reads runs by id only, and nothing constructs this id.

    `kind: "translation"` is the field to filter on if a future reader needs to tell them
    apart positively rather than relying on those three.

    Never fatal. A transcript must not be lost because a bookkeeping write failed; the whole
    point of the function above is that translation is the optional half.
    """
    if not video_id or db is None:
        return
    try:
        cost = float(getattr(translation, "cost_usd", 0.0) or 0.0)
        #: The part a user's own OpenRouter ledger already holds: the owner's pot skips it.
        ledgered = float(getattr(translation, "ledgered_usd", 0.0) or 0.0)
        now = datetime.now(UTC)
        db.collection("videos").document(video_id).collection("runs").document(
            f"translation-{now.strftime('%Y%m%dT%H%M%S%f')}"
        ).set(
            {
                "engine": "gemini",
                "kind": "translation",
                "stage": "done",
                "startedAt": now,
                "model": getattr(translation, "model", None),
                "usage": {
                    "estimatedCostUsd": cost,
                    **({"ledgeredUsd": ledgered} if ledgered > 0 else {}),
                },
                "error": None,
                "failureKind": None,
            }
        )
    except Exception:  # noqa: BLE001 - bookkeeping must never cost the transcript
        log.warning("could not record translation spend for %s", video_id, exc_info=True)


#: How long a transcript task waits to run again after its audio download failed on every
#: attempt, by retry. The failure is YouTube throttling this IP, which a few minutes cures.
#: Bounded: after the last the task stays failed, and says so.
DOWNLOAD_REQUEUE_SECONDS = (300, 900, 3600)


def requeue_after_download_failure(task: Task, config: Config, exc: BaseException) -> bool:
    """Queue the transcript task again, later, when only the audio download failed.

    Only `AudioDownloadFailed`: no transcriber was asked and nothing was spent, so running it
    again is free of consequence. A failed or refused audio ask is a different failure and is
    not re-run here, because re-running it could spend again.

    The new task is a new task (a new id, so a new gateway request id), carrying a retry count
    in its payload. Returns whether one was queued.
    """
    if not isinstance(exc, transcript_module.AudioDownloadFailed) or not task.video_id:
        return False
    if getattr(config, "cloud", False):
        # A datacenter's refusal does not clear in an hour, and the person is waiting: the
        # failure says in words to upload the file instead.
        return False
    retries = int(task.payload.get("downloadRetries") or 0)
    if retries >= len(DOWNLOAD_REQUEUE_SECONDS):
        log.error(
            "%s: audio download failed after %d re-queues; leaving the task failed",
            task.video_id,
            retries,
        )
        return False
    wait = DOWNLOAD_REQUEUE_SECONDS[retries]
    queue.TaskQueue(config).enqueue(
        "transcript",
        video_id=task.video_id,
        payload={**task.payload, "downloadRetries": retries + 1},
        not_before=datetime.now(UTC) + timedelta(seconds=wait),
        runner=task.runner,
        uid=task.uid,
    )
    log.warning(
        "%s: audio download failed on every attempt; transcript task re-queued in %d s (%d/%d)",
        task.video_id,
        wait,
        retries + 1,
        len(DOWNLOAD_REQUEUE_SECONDS),
    )
    return True


def mark_transcript_failed(
    task: Task, db: firestore.Client, error: str, reason: str | None = None
) -> None:
    """Record the failure on the video, with a typed reason beside the text.

    `transcriptError` stays: it is what a person reads. `transcriptFailure.reason` is what a
    caller branches on, and the two are written together so the typed field can never drift
    into describing a different failure from the message beside it.

    **An unrecognised or absent reason becomes `transcription_failed`**, the retryable one.
    A new failure mode therefore arrives as "try again" rather than as "never again", which
    is the safe direction for a caller deciding whether to resubmit.
    """
    if not task.video_id:
        return
    from .transcript import TRANSCRIPT_FAILURE_REASONS  # noqa: PLC0415 - avoids a cycle

    # A retry that fails on a video which already has a transcript must not demote it.
    # This is not hypothetical: a released stale task re-ran, hit YouTube's 403, and marked
    # a video's `youtube_auto` transcript failed while the file and the report built from it
    # were intact. The task's own row records the failure; the video's status describes the
    # transcript that exists, not the last attempt to replace it.
    video = db.collection("videos").document(task.video_id).get().to_dict() or {}
    if video.get("transcriptPath"):
        log.warning(
            "%s: transcript retry failed but a %s transcript is already stored; "
            "status left alone: %s",
            task.video_id,
            video.get("transcriptSource"),
            error[:200],
        )
        return

    typed = reason if reason in TRANSCRIPT_FAILURE_REASONS else "transcription_failed"
    db.collection("videos").document(task.video_id).set(
        {
            "transcriptStatus": "failed",
            "transcriptError": error[:1000],
            "transcriptFailure": {"reason": typed, "message": error[:1000]},
        },
        merge=True,
    )


def _user_settings(db: firestore.Client) -> dict[str, Any]:
    """The owner's transcript settings, with the defaults the rest of the plan assumes.

    A settings lookup must never fail the task: a missing or malformed field falls back
    rather than raising, because the cost of a wrong model size is a slower transcript and
    the cost of an exception here is no transcript at all.
    """
    defaults: dict[str, Any] = {
        "whisperMaxMinutes": transcript_module.DEFAULT_WHISPER_MAX_MINUTES,
        "reportLanguage": translate_module.DEFAULT_TARGET_LANGUAGE,
    }
    try:
        # The owner's. The ceiling on what will be transcribed is a property of the machine's
        # owner, not a preference of whoever queued the video.
        settings = owner_module.settings(db)
        if settings:
            minutes = settings.get("whisperMaxMinutes")
            if isinstance(minutes, int | float) and minutes > 0:
                defaults["whisperMaxMinutes"] = float(minutes)
            language = settings.get("reportLanguage")
            if isinstance(language, str) and language.strip():
                defaults["reportLanguage"] = language.strip()
    except Exception:  # noqa: BLE001 - a settings lookup must not fail the task
        log.debug("could not read transcript settings", exc_info=True)
    return defaults


def mark_run_failed(
    task: Task,
    db: firestore.Client,
    error: str,
    kind: str = "internal",
    reason: str | None = None,
) -> None:
    """Put the failure where the job monitor already looks, with its kind.

    `unsupported_media` is the one that changes what the UI offers: it means this video will
    never work on this arm, so the answer is the other arm rather than a retry button.
    """
    if not task.video_id or not task.run_id:
        return
    run_ref = (
        db.collection("videos")
        .document(task.video_id)
        .collection("runs")
        .document(task.run_id)
    )

    run_ref.set(
        {
            "stage": "failed",
            "error": error[:2000],
            "failureKind": kind,
            "finishedAt": datetime.now(UTC),
        },
        merge=True,
    )


def run_gemini_file_task(task: Task, config: Config, db: firestore.Client) -> None:
    """Arm A-prime: fetch the media locally, hand it to Gemini, publish the analysis.

    Reached only when Arm A already tried and Gemini refused to fetch the URL, so the run is
    sitting at `needs_file` rather than `failed`. Nothing here decides *whether* to do this —
    the dispatcher did, when it wrote the task.

    The analysis lands at the same path Arm A's would and carries the same engine, so the
    report, the compare view and the spend cap all treat it as what it is: a Gemini run.
    """
    if not task.video_id or not task.run_id:
        raise ValueError("a gemini_file_analyze task needs both videoId and runId")
    if not config.gemini_api_key:
        raise ValueError("GEMINI_API_KEY is unset; see worker/README.md")
    if not routing.is_owners_task(db, task.uid):
        raise ValueError("this step uses the owner's Gemini key, and the task is not theirs")

    run_ref = (
        db.collection("videos").document(task.video_id).collection("runs").document(task.run_id)
    )
    video_ref = db.collection("videos").document(task.video_id)
    video = (video_ref.get().to_dict()) or {}
    media_url = video.get("url") or None

    source = media_module.source_for(task.video_id, video)
    workdir = Path(tempfile.mkdtemp(prefix="vid2lang-file-"))
    local_media: Path | None = None
    probed: dict[str, Any] | None = None

    # An upload is already in our bucket, so it is pulled once here and then serves the
    # metadata read, the analysis, and the thumbnail. Doing it before the budget check is
    # deliberate: only the file can say how long it is, and a cap tested against a duration
    # of zero would let any video through however long it turned out to be.
    if source.is_upload:
        local_media = media_module.fetch(source, storage_for(config), workdir)
        probed = media_module.probe(local_media)
        duration = float(probed["durationSeconds"])
        if video.get("metadataPending"):
            frame = media_module.extract_frame(
                local_media, workdir, duration, has_video=bool(probed.get("hasVideo"))
            )
            stored = (
                thumbnail_module.store_file(task.video_id, frame, storage_for(config))
                if frame
                else None
            )
            video_ref.set(
                {
                    "durationSeconds": int(duration),
                    "metadataPending": False,
                    "uploadWidth": probed.get("width"),
                    "uploadHeight": probed.get("height"),
                    # No picture at all: nothing to classify, and one still frame is the
                    # whole of what the model can be shown.
                    **({} if probed.get("hasVideo") else {"motionStatus": "skipped"}),
                    **({"thumbnail": stored} if stored else {}),
                },
                merge=True,
            )
            log.info(
                "read metadata for upload %s: %.0fs, %sx%s, audio=%s",
                task.video_id,
                duration,
                probed.get("width"),
                probed.get("height"),
                probed.get("hasAudio"),
            )

    # Facebook jobs are created from a URL alone — no Data API, and a Cloud Function cannot
    # run yt-dlp — so the title and duration are placeholders until here. Reading them now
    # also means the budget check below is made on the real duration rather than on zero,
    # which would let any video through however long it turned out to be.
    elif video.get("metadataPending"):
        info = gemini_file_module.probe(task.video_id, media_url)
        duration = float(info.get("duration") or 0)
        video_ref.set(
            {
                "title": gemini_file_module.title_from(info),
                "channel": info.get("uploader") or info.get("channel") or video.get("channel"),
                "channelId": info.get("uploader_id") or info.get("channel_id") or "",
                "durationSeconds": int(duration),
                "publishedAt": gemini_file_module.upload_date(info),
                "thumbnailUrl": info.get("thumbnail") or None,
                # The full post text. On a Facebook reel this is often the only statement of
                # what the video was *for*, which no amount of looking at frames recovers.
                "description": info.get("description") or "",
                "metadataPending": False,
            },
            merge=True,
        )

        # Facebook's own thumbnail URLs are signed and expire, so a list built on them shows
        # images today and broken ones next week. The worker has the video in front of it
        # anyway; storing a small copy costs a second.
        if (video.get("platform") or "youtube") != "youtube":
            stored = thumbnail_module.store(
                task.video_id, info.get("thumbnail"), storage_for(config)
            )
            if stored:
                video_ref.set({"thumbnail": stored}, merge=True)
        log.info("read metadata for %s: %r, %.0fs", task.video_id, info.get("title"), duration)
    else:
        duration = float(video.get("durationSeconds") or 0)

    # The same cap Arm A checks, for the same engine. A run that arrives here has not been
    # billed yet — Arm A was refused before it spent anything — so this is the first and only
    # budget test for it.
    decision = budget_module.verdict(
        db, "gemini", gemini_file_module.estimate_cost_usd(duration), exclude_run_id=task.run_id
    )
    if not decision.allowed:
        run_ref.set(
            {
                "stage": "paused",
                "error": decision.reason,
                "failureKind": None,
                "budget": {
                    "spentUsd": decision.spent_usd,
                    "capUsd": decision.cap_usd,
                    "wouldAddUsd": decision.would_add_usd,
                    "unreadable": decision.unknown,
                },
            },
            merge=True,
        )
        log.warning("arm A-prime paused for %s: over budget", task.video_id)
        return

    run_ref.set({"stage": "downloading", "startedAt": datetime.now(UTC)}, merge=True)

    arm = gemini_file_module.GeminiFileArm(
        config.gemini_api_key,
        report_language=_user_settings(db)["reportLanguage"],
        # A file with no video stream. The model is told so rather than left to invent a
        # picture, which is what it did on the first audio-only upload through this path.
        audio_only=bool(probed is not None and not probed.get("hasVideo")),
    )
    uploaded = None

    try:
        # Already on disk for an upload; fetched with yt-dlp for anything with a URL.
        #: Three attempts, as on the eyes path. A download failure here is a *visible* task
        #: error rather than a silent fall to paid, which is why it was left at one attempt
        #: first -- but a visible error is still a failed report, and the measured
        #: one-in-three transient 403 would cost that report a third of the time. Settled
        #: answers ("Sign in to confirm your age") are still asked once: this arm exists
        #: because Gemini refused, and an age gate is the case `cookies_from_browser` is for.
        media = local_media or gemini_file_module.download(
            task.video_id,
            workdir,
            config.cookies_from_browser,
            url=media_url,
            attempts=3,
            purpose="analysis",
        )
        run_ref.set({"stage": "analyzing"}, merge=True)

        storage = storage_for(config)

        uploaded = arm.upload(media)
        measured = arm.count_tokens(uploaded)
        outcome = arm.analyze(uploaded)

        result = outcome["analysis"]
        validate_analysis(result)

        path = storage.write_json(f"analyses/{task.video_id}/gemini/{task.run_id}.json", result)

        run_ref.set(
            {
                "stage": "rendering",
                "analysisPath": path,
                "armVariant": "file",
                "model": gemini_file_module.MODEL,
                "chunkCount": 1,
                "usage": _analysis_usage(outcome, measured, duration),
                "error": None,
                "failureKind": None,
            },
            merge=True,
        )
        log.info(
            "arm A-prime analysed %s: %d measured input tokens, %d output tokens",
            task.video_id,
            measured,
            outcome["output_tokens"],
        )
    finally:
        if uploaded is not None:
            arm.delete(uploaded)
        shutil.rmtree(workdir, ignore_errors=True)


def delete_handoff_object(storage: Any, path: str | None) -> bool:
    """Delete our copy of the media, returning whether anything was deleted.

    Extracted from the two `finally` blocks that had it inline, because a structural test can
    only prove the *text* is there. A mutation turning `if eyes_object is not None:` into
    `if False:` left `delete(eyes_object)` sitting in the file and the test green -- the delete
    was unreachable and nothing said so. A named function can be called by a test instead.

    **The failure is logged, not raised.** A leaked object is a working signed link to a
    private video's bytes until the signature lapses, so it must be visible; but the run's
    answer is already in hand by here, and failing the run over cleanup would throw away work
    that succeeded. `storage.lifecycle.json` deletes the prefix at a day old as a backstop.
    """
    if path is None:
        return False
    try:
        storage.delete(path)
    except Exception as error:  # noqa: BLE001 - a leaked object must be visible
        log.error("could not delete %s: %s", path, error)
        return False
    log.info("deleted %s", path)
    return True


def _analysis_usage(outcome: dict[str, Any], measured: int, duration: float) -> dict[str, Any]:
    """The analysis half of a run's usage, including what the cap is charged.

    Lifted out of the completion write so the cap rule can be tested directly as well as at
    its call site -- but a test of this alone is not enough, and the call site is asserted too:
    this project has twice shipped a well-tested helper that nothing called.
    """
    return {
            "inputTokens": outcome["input_tokens"],
            "outputTokens": outcome["output_tokens"],
            "measuredInputTokens": measured,
            "estimatedInputTokens": gemini_file_module.estimate_input_tokens(duration),
            "estimatedCostUsd": gemini_file_module.estimate_cost_usd(duration),
    }


def run_classify_motion_task(task: Task, config: Config, db: firestore.Client) -> None:
    """Measure how much a video moves and record it, so Arm A knows what to ask Gemini for.

    Arm A is a Cloud Function and a Cloud Function cannot run ffmpeg, so this is the only
    place the question can be answered — and the run waits on the answer. That makes failing
    quietly the wrong thing to do twice over: a video stuck at `pending` is a run that never
    starts. Every path out of here sets a terminal status.

    Measured against the smallest stream the platform will serve, over range requests, so a
    two-hour video costs a few megabytes rather than a download.
    """
    if not task.video_id:
        raise ValueError("a classify_motion task with no videoId")

    video_ref = db.collection("videos").document(task.video_id)
    video = video_ref.get().to_dict() or {}

    def finish(status: str, measure: dict | None = None) -> None:
        video_ref.set({"motionStatus": status, "motion": measure}, merge=True)

    if not motion_module.available():
        log.warning("ffmpeg is not installed; not classifying %s", task.video_id)
        finish("skipped")
        return

    upload = media_module.source_for(task.video_id, video)
    try:
        if upload.is_upload:
            # Measured on the file itself. The windowed sampler seeks with `-ss`, which on a
            # local file is free — so this is cheaper here than it is over range requests.
            with tempfile.TemporaryDirectory(prefix="vid2lang-motion-") as tmp:
                local = media_module.fetch(upload, storage_for(config), Path(tmp))
                measured = motion_module.measure(str(local))
        else:
            measured = motion_module.measure(_smallest_stream(task.video_id, video.get("url")))
    except Exception:  # noqa: BLE001 - an unmeasurable video is analysed as ordinary video
        log.warning("could not measure motion for %s", task.video_id, exc_info=True)
        finish("failed")
        return

    kind = motion_module.classify(measured)
    finish("ready", {**measured.as_dict(), "class": kind})
    log.info(
        "%s is %s: motion p90 %.3f, drift %.3f",
        task.video_id,
        kind,
        measured.motion_p90,
        measured.drift,
    )


def _smallest_stream(video_id: str, url: str | None) -> str:
    """A direct media URL for the lowest-quality stream the platform will serve.

    Lowest quality on purpose. The measurement downscales to 64x36 grey anyway, so a higher
    resolution buys nothing and costs bandwidth on a file we are only going to look at twelve
    three-second windows of.
    """
    import yt_dlp

    target = url or f"https://www.youtube.com/watch?v={video_id}"
    options = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "format": "worstvideo[ext=mp4]/worstvideo/worst",
    }
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(target, download=False) or {}
    direct = info.get("url")
    if not direct and info.get("requested_formats"):
        direct = info["requested_formats"][0].get("url")
    if not direct:
        raise RuntimeError(f"no direct stream for {target}")
    return str(direct)


def run_render_pdf_task(task: Task, config: Config, db: firestore.Client) -> None:
    """Make the PDF twin of a report that has already been rendered to Markdown.

    The Markdown is fetched rather than rebuilt. That is what makes the two documents twins
    by construction: there is one renderer, it ran in a Cloud Function, and this reads its
    output. A second renderer here would drift, and the drift would show up as two files
    claiming to be the same report.

    A PDF that cannot be made must not take the report down with it. The report is already
    written, already readable, and already in the archive; this failing means one button is
    absent from one page. So the task fails loudly in the log and the queue, and nothing
    touches the report document.
    """
    engine = str(task.payload.get("engine") or "")
    storage_path = str(task.payload.get("storagePath") or "")
    if not task.video_id or not engine or not storage_path:
        raise ValueError(
            f"a render_pdf task missing videoId, engine or storagePath: {task.task_id}"
        )

    store = storage_for(config)
    markdown = store.read_text(storage_path)
    if markdown is None:
        raise FileNotFoundError(f"no report at {storage_path}")

    report_ref = db.collection("reports").document(f"{task.video_id}_{engine}")
    snapshot = report_ref.get()
    if not snapshot.exists:
        # The report was removed between this task being queued and being claimed — a free
        # report superseded by a paid one, or a deletion. Writing the PDF anyway would put an
        # orphan in the bucket, and `set(..., merge=True)` afterwards would *recreate* the
        # report document as a fragment with nothing in it but three PDF fields.
        log.info("%s %s: the report is gone; not making a PDF for it", task.video_id, engine)
        return
    report = snapshot.to_dict() or {}

    # The run this task was queued for may already have been superseded — a transcript
    # upgrade re-renders, and the re-render queues its own task. Publishing this one's paths
    # onto the newer document would leave `pdfRunId` naming a run whose Markdown nobody is
    # reading, and `hasCurrentPdf` would then hide a PDF that is in fact fine.
    current_run = report.get("runId")
    if task.run_id and current_run and current_run != task.run_id:
        log.info(
            "%s %s: run %s was superseded by %s before its PDF was made; skipping",
            task.video_id,
            engine,
            task.run_id,
            current_run,
        )
        return

    title = report.get("titleTranslated") or report.get("title") or task.video_id
    rendered = pdf_module.render_pdf(
        markdown, title=str(title), thumbnail=pdf_module.report_thumbnail(report, store)
    )

    run_id = task.run_id or str(current_run or "latest")
    pdf_path = f"reports/{task.video_id}/{engine}/{run_id}.pdf"
    latest_path = f"reports/{task.video_id}/{engine}/latest.pdf"
    for path in (pdf_path, latest_path):
        store.write_bytes(path, rendered.data, "application/pdf")

    # `update`, never `set(merge=True)`, and that is the whole of the guard.
    #
    # The existence check above ran before the render, and rendering takes seconds — long
    # enough for somebody to delete the report in another tab. `set(merge=True)` does not
    # fail on a missing document, it *creates* one, and this project has already watched that
    # turn a deleted report into a three-field fragment with no title, no body and no run,
    # which reads as corruption rather than as a deletion. `update` refuses to create: if the
    # document has gone, it raises and nothing is written.
    #
    # A check followed by a write is a window. This closes it without a transaction, because
    # the condition wanted — "only if it still exists" — is one Firestore enforces itself.
    try:
        report_ref.update(
            {
                "pdfPath": pdf_path,
                "latestPdfPath": latest_path,
                "pdfRunId": run_id,
                "pdfContentHash": pdf_module.content_hash(rendered.data),
            }
        )
    except NotFound:
        # The PDF is left in the bucket rather than chased. It is orphaned and it is cheap,
        # and deleting it from here would mean this task tidies a path it does not own —
        # which is how a race becomes a deletion of the wrong file.
        log.info(
            "%s %s: the report went away while its PDF was rendering; nothing written",
            task.video_id,
            engine,
        )
        return

    log.info("%s %s: PDF twin written, %s", task.video_id, engine, rendered)


def run_agentic_eyes_task(task: Task, config: Config, db: firestore.Client) -> None:
    """The eyes half of an agentic report: windows in, one continuous shot list out.

    The analysis is already in storage — the Function that ran it stops at `analyzing` and
    queues this. Finishing here means writing the shot list, moving the run to `rendering`
    with an `eyesPath`, and letting `onAnalysisReady` build the report from both halves. It
    is deliberately not rendering anything itself: one renderer produces every report, and it
    is the TypeScript one.

    Uploads are refused for now rather than half-supported. An uploaded file has no URL for
    the interactions API to fetch, and pretending otherwise would fail deep inside a window
    after paying for the earlier ones.
    """
    if not task.video_id or not task.run_id:
        raise ValueError("an agentic_eyes task needs both videoId and runId")
    if not config.gemini_api_key:
        raise ValueError("GEMINI_API_KEY is unset; see worker/README.md")
    if not routing.is_owners_task(db, task.uid):
        raise ValueError("this step uses the owner's Gemini key, and the task is not theirs")

    run_ref = (
        db.collection("videos").document(task.video_id).collection("runs").document(task.run_id)
    )
    video = (db.collection("videos").document(task.video_id).get().to_dict()) or {}
    duration = float(video.get("durationSeconds") or 0)

    # `url` is only stored where it cannot be derived from the id; see `video_uri`.
    url, platform = eyes_module.video_uri(video, task.video_id)
    if not url:
        run_ref.set(
            {
                "stage": "failed",
                "failureKind": "unsupported_media",
                "error": (
                    "agentic eyes cannot read an uploaded file yet; this needs a video URL"
                    if platform == "upload"
                    else f"agentic eyes has no URL for this {platform} video"
                ),
            },
            merge=True,
        )
        return

    # Same pot as the analysis: this is Gemini's model on Gemini's key.
    decision = budget_module.verdict(
        db,
        "gemini",
        eyes_module.estimate_cost_usd(duration),
        exclude_run_id=task.run_id,
    )
    if not decision.allowed:
        run_ref.set(
            {
                "stage": "paused",
                "error": decision.reason,
                "failureKind": None,
                "budget": {
                    "spentUsd": decision.spent_usd,
                    "capUsd": decision.cap_usd,
                    "wouldAddUsd": decision.would_add_usd,
                    "unreadable": decision.unknown,
                },
            },
            merge=True,
        )
        log.warning(
            "agentic eyes paused for %s: %s",
            task.video_id,
            "budget unreadable" if decision.unknown else "over budget",
        )
        return

    run_ref.set({"stage": "analyzing"}, merge=True)

    #: **Asked again before every window, and written as each one lands.** The check above
    #: runs once, on an estimate, and an agentic window is not bounded by its estimate; and
    #: the usage used to be written after the last window, so a run that failed halfway had
    #: billed windows that appeared nowhere. See `eyes_ledger`.
    ledger = EyesLedger(db, run_ref, task.run_id)

    try:
        shots, usage = eyes_module.run(
            config.gemini_api_key,
            str(url),
            duration,
            _user_settings(db)["reportLanguage"],
            before_window=ledger.before_window,
            after_window=ledger.after_window,
            on_partial=ledger.on_partial,
        )
    except eyes_module.EyesError as error:
        if getattr(error, "kind", None) != "content_blocked":
            raise
        # Prohibited content and recitation are not retried: the filter reads
        # the subject matter, which does not change.
        reason = "recitation" if "recitation" in str(error) else "prohibited_content"
        run_ref.set(
            {
                "stage": "failed",
                "failureKind": "content_blocked",
                "error": str(error)[:300],
                "contentBlock": {"reason": reason, "attempt": 1},
            },
            merge=True,
        )
        log.warning("agentic eyes blocked for %s: %s", task.video_id, reason)
        return

    partial = ledger.partial_record()
    if partial is not None and not shots:
        #: Stopped before a single window was made: nothing to render. See `pause_fields`.
        run_ref.set(pause_fields(partial), merge=True)
        log.warning("agentic eyes paused for %s before its first window", task.video_id)
        return

    storage = storage_for(config)
    path = storage.write_json(
        f"analyses/{task.video_id}/agentic/{task.run_id}.eyes.json", {"shots": shots}
    )

    #: `update`, not `set(merge=True)`: a dotted key in a `set` becomes a literal field name.
    #: There is no usage in this write -- every window wrote its own (`EyesLedger`), and adding
    #: the totals again would count each paid window twice. See `finish_fields`.
    run_ref.update(finish_fields(path, partial))
    log.info(
        "agentic eyes finished for %s: %d shots over %d windows, $%.3f",
        task.video_id,
        len(shots),
        len(eyes_module.windows(duration)),
        usage.cost_usd,
    )


#: How long a re-alignment waits, by attempt. Bounded on purpose: the aligner being down is a
#: reason to try later, and after the last of these it is a reason to stop pretending it will
#: come back within this run's useful life.
ALIGN_RETRY_SECONDS = (300, 900, 3600)


def _record_untimed(
    run_ref: Any, parts: list[dict[str, Any]], reason: str, *, deferred: bool
) -> None:
    """Write every part as untimed, with the reason.

    **Called when giving up, not only when succeeding, and that is the point.** A consumer that
    reads "no entry for this part" has to guess, and every guess it can make is wrong: treating
    absent as timed ships untrustworthy captions, treating absent as untimed hides that nothing
    ever looked. An explicit `timed: false` with a reason says which happened.
    """
    run_ref.set(
        {
            "alignment": {
                "parts": [
                    {
                        "partId": str(part.get("id") or ""),
                        "timed": False,
                        "accepted": False,
                        "why": reason,
                    }
                    for part in parts
                ],
                "timedParts": 0,
                "totalParts": len(parts),
                #: Distinguishes "waiting for another attempt" from "no attempt is coming".
                "deferred": deferred,
                "why": reason,
            }
        },
        merge=True,
    )


def run_align_captions_task(task: Task, config: Config, db: firestore.Client) -> None:
    parts = [part for part in (task.payload.get("parts") or []) if isinstance(part, dict)]
    video_id = task.video_id or ""
    run_id = task.run_id or task.task_id
    run_ref = db.collection("runs").document(run_id)

    if not parts:
        #: Not a deferral. A manifest with no parts will have no parts next time either.
        _record_untimed(run_ref, [], "the task carried no parts to align", deferred=False)
        log.warning("align_captions %s carried no parts", task.task_id)
        return

    client = aligner_client.client_for(config, storage_for(config))
    try:
        if client is None:
            raise aligner_client.AlignerUnavailable("the worker has no credentials to start a job")
        alignment = client.align(video_id, run_id, parts)
    except aligner_client.AlignerUnavailable as error:
        _defer_alignment(task, config, db, run_ref, parts, error.reason)
        return

    run_ref.set(
        {
            "alignment": {
                "parts": [
                    {
                        "partId": part.part_id,
                        "timed": part.timed,
                        "accepted": part.accepted,
                        "offsetSeconds": part.offset_seconds,
                        "why": part.why,
                        "error": part.error,
                        #: Completeness travels beside the verdict, never inside it. The
                        #: report decides what to say from these; see
                        #: `renderCompleteness` in packages/shared.
                        "coverage": part.coverage,
                        "coverageWhy": part.coverage_why,
                        "missingWords": part.missing_words,
                        "substitutedWords": part.substituted_words,
                        "longestMissingRun": part.longest_missing_run,
                        "longestMissingAt": part.longest_missing_at,
                    }
                    for part in alignment.parts
                ],
                "timedParts": alignment.timed_parts,
                "totalParts": len(alignment.parts),
                "deferred": False,
            }
        },
        merge=True,
    )
    log.info(
        "aligned %s: %d/%d parts timed",
        video_id,
        alignment.timed_parts,
        len(alignment.parts),
    )


def _defer_alignment(
    task: Task,
    config: Config,
    db: firestore.Client,
    run_ref: Any,
    parts: list[dict[str, Any]],
    reason: str,
) -> None:
    """Queue another attempt, or stop and record the parts as untimed.

    `attempts` is already incremented by the claim, so the first run of a task reads 1.
    """
    attempt = max(1, task.attempts)
    if attempt > len(ALIGN_RETRY_SECONDS):
        #: Out of attempts. Recording untimed here is what stops a video sitting with no
        #: alignment record at all -- see `_record_untimed`.
        _record_untimed(
            run_ref, parts, f"the aligner was unavailable after {attempt} attempts: {reason}",
            deferred=False,
        )
        log.error(
            "align_captions %s giving up after %d attempts: %s", task.task_id, attempt, reason
        )
        return

    wait = ALIGN_RETRY_SECONDS[attempt - 1]
    queue.TaskQueue(config).enqueue(
        "align_captions",
        video_id=task.video_id,
        run_id=task.run_id,
        payload=dict(task.payload),
        not_before=datetime.now(UTC) + timedelta(seconds=wait),
        runner=task.runner,
        uid=task.uid,
    )
    _record_untimed(run_ref, parts, f"the aligner was unavailable: {reason}", deferred=True)
    log.warning(
        "align_captions %s deferred %ds (attempt %d): %s", task.task_id, wait, attempt, reason
    )


def run_eyes_range_task(task: Task, config: Config, db: firestore.Client) -> None:
    """A time-ranged eyes request (step D). Everything is in `eyes_range`; see its docstring.

    No run, no job: `task.run_id` and `task.job_id` are None, so the daemon's run-failure
    handling does not apply, and the request document carries its own typed failure.
    """
    from . import eyes_range

    deps = eyes_range.build_deps(config, db, route=_router_of(config, db, task))
    eyes_range.run(db, task.payload, deps, uid=task.uid)


def run_eyes_overview_task(task: Task, config: Config, db: firestore.Client) -> None:
    """A whole-video eyes overview (step D, W10): one ask over the whole file."""
    from . import eyes_range

    eyes_range.run(
        db,
        task.payload,
        eyes_range.build_deps(config, db, route=_router_of(config, db, task)),
        overview=True,
        uid=task.uid,
    )


HANDLERS = {
    "transcript": run_transcript_task,
    "align_captions": run_align_captions_task,
    "gemini_file_analyze": run_gemini_file_task,
    "agentic_eyes": run_agentic_eyes_task,
    "eyes_range": run_eyes_range_task,
    "eyes_overview": run_eyes_overview_task,
    "classify_motion": run_classify_motion_task,
    "render_pdf": run_render_pdf_task,
}
