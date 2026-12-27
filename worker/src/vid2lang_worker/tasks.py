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
    bloomwinnow_video,
    queue,
    router_bloomwinnow,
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
    {"youtube_manual", "bloomwinnow_audio", "none_no_speech"}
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
    """What makes this task's audio asks its own jobs at the gateway.

    THIS TASK and its attempt, not the attempt alone: a repeat request id rejoins its first job
    and hands back its answer, a FAILED one included, so a retry through a new task (attempts
    restart at 1) would be handed the old failure for ever. Seen on 2026-12-18, when the retry of
    one video rejoined the first run's job and answered in 4 s without asking a seat.
    """
    return f"{task.task_id}-{max(1, task.attempts)}"


def _routed(config: Config, db: Any, task: Task, given: Any) -> Any:
    """The router this task's user may use: `given`, untouched, unless their plan names OpenRouter.

    For the owner without an OpenRouter connection (every task today) this returns `given` itself.
    """
    return routing.router_for(
        config, db, given, uid=task.uid, task_id=task.task_id, run_id=task.run_id
    )


def _router_of(config: Config, db: Any, task: Task) -> Any:
    """`_routed` as the one-argument function the deps builders take."""
    return lambda given: _routed(config, db, task, given)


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

    #: The audio is asked of bloomwinnow part by part, and that is the only transcriber: no
    #: model runs on this machine and there is no fallback to one. A failure is a typed
    #: failure. The transcriber is made for every task and CALLED only when audio is actually
    #: transcribed (a captions-only job never reaches it).
    transcriber = audio_transcript.transcriber_for(
        config,
        db,
        storage,
        task.video_id,
        audio_attempt_token(task),
        route=_router_of(config, db, task),
        billed_to_uid=None if routing.is_owners_task(db, task.uid) else task.uid,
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
            # A retry starts by publishing the captions, and if the audio step then fails
            # (YouTube's 403 on the download is one run in three) the captions would be all
            # that is left: the transcript that took a seat's minutes would be gone. Seen on
            # 2026-12-18, bloomwinnow_audio was replaced by
            # youtube_auto and the retry then failed on the download.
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
            # Set by a free job that did not ask for the audio to be transcribed. Captions for
            # a large channel take minutes and transcribing takes a seat's time; running it
            # because none of the captions validated would spend a resource nobody offered.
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
    gateway = router_bloomwinnow.text_router(config, db)
    if task is not None:
        # This task's own routing: the same router for the owner, an OpenRouter-only one for a
        # user who connected only that (the cloud worker among them).
        gateway = _routed(config, db, task, gateway)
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
        # The plans are out. The transcript is still the deliverable and still correct, so it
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

    if task.type == "gemini_file_analyze":
        existing = run_ref.get().to_dict() or {}
        if existing.get("reportRoute") == "worker-file":
            #: **`link_unreadable` is recorded as itself, because it is ours.**
            #:
            #: §15.20 (5e31189) added it for "vid2lang's links that expired mid-batch" -- our
            #: signed link dying while the gateway was still working. The job ends at once,
            #: with no walk and no paid option, because every seat and the paid call would
            #: fetch the same dead link. So on this route it is a bug on our side, not a seat
            #: declining, and filing it under "worker failed" would bury the one failure whose
            #: cause is entirely in our hands. The paid path still makes the report.
            link_dead = reason == "link_unreadable"
            if link_dead:
                log.error(
                    "OUR SIGNED LINK DIED mid-ask for run %s (%s). The report falls to the "
                    "paid path. This is ours to fix, not the gateway's: %s",
                    task.run_id,
                    task.video_id,
                    error[:300],
                )
            run_ref.set(
                {
                    "stage": "deferred",
                    #: Now, not a delay: nothing is waited for. The worker is finished with it
                    #: and the task is `failed`, which `release_stale` cannot revive (it takes
                    #: only `claimed` and `running`), so the in-flight guard will not see it
                    #: and no retry can race the paid attempt.
                    "retryAfter": datetime.now(UTC),
                    "reportRoute": "functions-url",
                    "reportRouteWhy": (
                        f"link_unreadable: {error[:300]}"
                        if link_dead
                        else f"worker failed: {error[:300]}"
                    ),
                    "error": error[:2000],
                    "failureKind": None,
                },
                merge=True,
            )
            log.warning(
                "worker could not make the default report for run %s; handing it to the paid "
                "path: %s",
                task.run_id,
                error[:300],
            )
            return

    run_ref.set(
        {
            "stage": "failed",
            "error": error[:2000],
            "failureKind": kind,
            "finishedAt": datetime.now(UTC),
        },
        merge=True,
    )


def run_gemini_file_task(
    task: Task, config: Config, db: firestore.Client, *, web_only: bool = False
) -> None:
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
    gateway_object: str | None = None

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

        # The gateway takes a file by link, not by upload, so the bytes go into our own
        # bucket and a signed URL points at them. Both gates have to pass: the switch, and
        # whether this container is one §15.20 will actually fetch.
        gateway = _routed(config, db, task, router_bloomwinnow.video_router(config, db))
        servable, why_not = gemini_file_module.gateway_can_serve(
            media, audio_only=bool(probed is not None and not probed.get("hasVideo"))
        )
        if gateway is not None and not servable:
            log.info("arm A-prime stays on Gemini for %s: %s", task.video_id, why_not)
            gateway = None

        channel: list[str] | None = None
        seat_windows: list[tuple[float, float]] | None = None
        size_bytes = media.stat().st_size

        #: **The bitrate guard, after the download and before anything is uploaded or asked.**
        #:
        #: The gateway reads our copy out of the bucket over the internet, and on a
        #: high-bitrate long video that read costs more than the Gemini call it avoids --
        #: everything above about 5 Mbps on three hours. The download itself is free ingress,
        #: so at this point nothing has been spent and the route can still be declined for
        #: nothing. Checked here rather than at the route decision because the bitrate is not
        #: known until the file exists.
        saves, why_no_saving = (True, "")
        if gateway is not None and duration > bloomwinnow_video.WEB_MAX_SECONDS:
            saves, why_no_saving = gemini_file_module.seats_would_save(size_bytes, duration)
            if not saves:
                log.info("seats skipped for %s: %s", task.video_id, why_no_saving)
                run_ref.set({"reportRouteWhy": why_no_saving}, merge=True)

        if gateway is not None and bloomwinnow_video.video_sub_enabled(db) and not web_only:
            fits_one, _why = bloomwinnow_video.web_route_reason(size_bytes, duration)
            if not fits_one and saves and duration > 0:
                #: One window per `seat_span_seconds`, bytes-bound or clock-bound depending
                #: on the file: a 400 MB cap on an hour-long window is a bitrate cap of about
                #: 0.93 Mbps, so anything below that is clock-bound at the hour instead.
                seat_windows = gemini_file_module.plan_seat_chunks(size_bytes, duration)
                if len(seat_windows) <= 1:
                    seat_windows = None

        #: **Logged because nothing else records it.** On the first live long-video run the
        #: bitrate, the guard's verdict, the span and the window count were all absent from
        #: the log and from the run document, and reading the decision back meant recomputing
        #: all four by hand from the file's size. This decision chooses between free and, on
        #: that run, $0.44; one line costs nothing and makes it answerable afterwards.
        if gateway is not None and duration > 0:
            span = (
                gemini_file_module.seat_span_seconds(size_bytes, duration)
                if seat_windows
                else None
            )
            windows = len(seat_windows) if seat_windows else 1
            paid_equivalent = gemini_file_module.paid_cost_usd(windows, duration)
            egress = gemini_file_module.egress_usd(size_bytes)
            #: **The guard's own quantities, not a bitrate cut-off.** `seats_would_save`
            #: compares the net saving per hour against `SEAT_MIN_SAVING_USD_PER_HOUR`; there
            #: is no bitrate threshold, and quoting one invents a figure the code never uses.
            per_hour = (paid_equivalent - egress) / max(
                1e-9, duration / 3600.0
            )
            #: Which limit chose the span, since the two differ by a lot: an hour of video at
            #: this bitrate is nowhere near the byte cap, so the clock binds and the window
            #: count follows from the duration rather than the file size.
            bound = (
                "clock"
                if span is not None
                and span >= bloomwinnow_video.WEB_MAX_SECONDS
                else "bytes"
            )
            log.info(
                "seat plan for %s: %.1f MB over %.0fs = %.3f Mbps, saves=%s "
                "($%.3f/h against $%.2f, %.1fx)%s, span=%s (%s), windows=%d, "
                "egress=$%.4f, paid-equivalent=$%.4f",
                task.video_id,
                size_bytes / 1e6,
                duration,
                size_bytes * 8 / duration / 1e6,
                saves,
                per_hour,
                gemini_file_module.SEAT_MIN_SAVING_USD_PER_HOUR,
                per_hour / gemini_file_module.SEAT_MIN_SAVING_USD_PER_HOUR,
                f" ({why_no_saving})" if why_no_saving else "",
                span,
                bound if span is not None else "one window",
                windows,
                egress,
                paid_equivalent,
            )

        if gateway is not None and bloomwinnow_video.video_sub_enabled(db) and seat_windows is None:
            fits, why_not_web = bloomwinnow_video.web_route_reason(
                media.stat().st_size, duration
            )
            if fits:
                #: `web_only` is the content-block re-ask. **No `api` in the list, ever.**
                #: The paid route already refused this video's content, so a fallover would
                #: buy the same refusal a second time -- and §15.20 lets `api` appear only
                #: last and only with a cap, which is the shape that makes that mistake easy.
                channel = (
                    [bloomwinnow_video.CHANNEL_WEB]
                    if web_only
                    else [bloomwinnow_video.CHANNEL_WEB, bloomwinnow_video.CHANNEL_API]
                )
            elif web_only:
                #: Nothing to fall back to, so this is the end of the re-ask rather than a
                #: reason to pay. The free report is already published and stands.
                log.info(
                    "web re-ask not offered for %s: %s", task.video_id, why_not_web
                )
                run_ref.set(
                    {"contentBlockReask": {"offered": False, "why": why_not_web}}, merge=True
                )
                return
            else:
                log.info("arm A-prime asks the paid channel for %s: %s", task.video_id, why_not_web)
        elif web_only:
            log.info("web re-ask skipped for %s: videoSub is off", task.video_id)
            run_ref.set(
                {"contentBlockReask": {"offered": False, "why": "videoSub is off"}}, merge=True
            )
            return

        outcome: dict[str, Any] | None = None
        measured = 0
        window_records: list[dict[str, Any]] | None = None

        if gateway is not None and seat_windows is not None:
            #: **The windowed seat route.** Uploaded once; signed per window, because a
            #: 6-hour signature cannot cover windows that each poll for up to 50 minutes and
            #: a lapsed link reads as `bad_file`, which on any list holding `api` pays.
            gateway_object, _first, content_type = gemini_file_module.upload_for_gateway(
                media, storage, task.video_id, task.run_id
            )
            object_path = gateway_object
            transcript_doc = storage.read_transcript(task.video_id)
            try:
                window_records = gemini_file_module.analyze_windows_via_gateway(
                    gateway,
                    arm,
                    lambda: storage.signed_url(object_path, hours=6),
                    content_type,
                    seat_windows,
                    task.video_id,
                    task.run_id,
                    size_bytes=size_bytes,
                    duration_seconds=duration,
                    transcript=transcript_doc,
                )
            except gemini_file_module.SeatPlanAbandoned as abandoned:
                #: **Not a fall to one paid windowless ask.** Three hours is about 1.1 M input
                #: tokens against a 940 K budget, so that ask would be refused after the
                #: download. Failing routes the run to `functions-url` -- Arm A, which chunks
                #: properly -- at today's price, and costs time rather than money.
                log.warning(
                    "seat plan abandoned for %s after %d of %d: %s",
                    task.video_id,
                    abandoned.done,
                    abandoned.planned,
                    abandoned,
                )
                raise gemini_file_module.GeminiFileError(
                    f"the seat plan could not be completed ({abandoned.reason}): "
                    f"{abandoned.done} of {abandoned.planned} windows answered",
                    "seat_plan_abandoned",
                ) from abandoned

        if gateway is not None and window_records is None:
            try:
                #: **One signature for the whole ask, and here that is sound.**
                #:
                #: The eyes route had to be changed to mint per window (17d5091), because it
                #: asks in sequence behind a 6 h link and only 7 of its windows fit. A-prime
                #: is the opposite shape: one windowless ask about the whole file, so the
                #: link is used once, within seconds of being signed.
                #:
                #: Which makes this the thing to revisit if A-prime is ever chunked -- the
                #: step after this one, per the owner's 2026-12-16 decision. The moment it asks
                #: window by window it inherits the eyes problem exactly, and this line is
                #: where it would have to grow a callable the way `eyes.run` now takes one.
                gateway_object, signed, content_type = gemini_file_module.upload_for_gateway(
                    media, storage, task.video_id, task.run_id
                )
                outcome = gemini_file_module.analyze_via_gateway(
                    gateway,
                    arm,
                    signed,
                    content_type,
                    duration,
                    task.video_id,
                    task.run_id,
                    channel=channel,
                    #: Read only when a subscription seat might see it: §15.20 refuses a
                    #: transcript on a paid-only ask, because the paid call hears the sound
                    #: itself. A missing transcript is not an error — a video whose
                    #: transcript has not been made yet, or that has no speech, gives `[]`,
                    #: and the seat is then told there is no sound rather than left to guess.
                    transcript=(
                        storage.read_transcript(task.video_id) if channel is not None else None
                    ),
                )
                #: What the answer came by, which is not always what was asked for. Recorded
                #: whenever a subscription seat was offered the file, both when it took it
                #: (the saving) and when it did not (the spend, with bloomwinnow's reason).
                if channel is not None:
                    _record_route(run_ref, outcome)
                #: Our own estimate is the only pre-flight number on this path, because the
                #: gateway measures a file inside the job and `measure: true` is not available
                #: for one. So `measured` is what the job actually billed for, after the fact,
                #: rather than a measurement taken before anything was spent.
                measured = outcome["input_tokens"]
            except Exception as error:  # noqa: BLE001 - re-raised below unless it is plumbing
                # The gateway could not pay Google, so this run pays Google itself. §15.20
                # bills a video ask to the calling account's own Google key, which is ours, so
                # the fallback spends what the gateway would have spent — without the gateway.
                # Nothing was spent on the refusal: a refusal sends nothing to Google.
                #
                # `gateway_object` is already assigned if the upload got that far, so the copy
                # in our bucket is still deleted by the cleanup below.
                reason = bloomwinnow_video.gateway_fallback_reason(error)
                if reason is None:
                    raise
                log.warning(
                    "bloomwinnow could not pay Google for %s (%s); using the direct path: %s",
                    task.video_id,
                    reason,
                    bloomwinnow_video.scrub_gateway_ids(str(error))[:300],
                )
                run_ref.set(
                    {
                        "gatewayFallback": {
                            "reason": reason,
                            "from": bloomwinnow_video.ROUTE_API,
                            "to": bloomwinnow_video.ROUTE_DIRECT,
                            "at": firestore.SERVER_TIMESTAMP,
                        }
                    },
                    merge=True,
                )
        if outcome is None:
            #: **A web-only re-ask must never reach this.** Below is the direct paid call to
            #: Google on our own key -- the exact spend the re-ask exists to avoid, and on a
            #: video whose content the paid filter has already refused twice. A caught
            #: exception on a path with a paid fallback is a silent invoice, so this is a
            #: raise rather than a quiet return.
            if web_only:
                raise gemini_file_module.GeminiFileError(
                    "the web re-ask produced no answer and this path has no paid fallback",
                    "internal",
                )
            uploaded = arm.upload(media)
            measured = arm.count_tokens(uploaded)
            outcome = arm.analyze(uploaded)
        if window_records is not None:
            _finish_seat_windows(
                window_records,
                gateway,
                arm,
                storage,
                lambda: storage.signed_url(str(gateway_object), hours=6),
                content_type,
                task,
                run_ref,
            )
            return

        result = outcome["analysis"]
        validate_analysis(result)

        path = storage.write_json(f"analyses/{task.video_id}/gemini/{task.run_id}.json", result)

        run_ref.set(
            {
                "stage": "rendering",
                "analysisPath": path,
                "armVariant": "file",
                #: **Not `gemini_file_module.MODEL` unconditionally.** That is the model the
                #: *ask* named, which is only ever right for the paid route; on a seat the
                #: program picks, and antigravity's catalog holds Claude models as well as
                #: Gemini ones. See `model_claim`.
                **bloomwinnow_video.model_claim(
                    outcome.get("route") if outcome else bloomwinnow_video.ROUTE_API,
                    outcome.get("seat") if outcome else None,
                    gemini_file_module.MODEL,
                ),
                "chunkCount": 1,
                #: **Who answered, and whether it was free, on the run itself.**
                #:
                #: "Was this report free, and who made it" had to be answered by reading the
                #: gateway's job or the daemon log; `modelSurface` was the only hint on the
                #: document. Now that the answer decides what the cap charges, it belongs
                #: where anyone auditing the cap will look.
                **_seat_identity(outcome, channel),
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
    except gemini_file_module.GeminiFileHeld as held:
        # A ceiling, not a verdict. Nothing reached Google and nothing was spent, so the run
        # is paused for the same sweep that picks up a budget pause, and no usage is written.
        run_ref.set(
            {"stage": "paused", "error": str(held), "failureKind": None},
            merge=True,
        )
        log.warning("arm A-prime held for %s: %s", task.video_id, held.reason)
        return
    finally:
        if uploaded is not None:
            arm.delete(uploaded)
        #: Our own object goes as soon as the answer is read, success or not. The media is a
        #: private video's bytes and the bucket is not where they live; the signed URL also
        #: outlives the job by design, so leaving the object would leave a working link to
        #: private media for as long as the signature lasts.
        delete_handoff_object(storage_for(config), gateway_object)
        shutil.rmtree(workdir, ignore_errors=True)


def _windows_usage(
    records: list[dict[str, Any]], outcomes: list[dict[str, Any]]
) -> dict[str, Any]:
    """What a windowed run bills, summed over the windows that actually billed.

    Not `_analysis_usage`: that one prices a single ask over the whole video, and a windowed
    run's cost is the sum of only the windows that reached the paid channel. Charging the cap
    for the whole video because one window was paid for would fill a $25 ceiling with work
    nobody paid for -- the bug the cap correction of 2026-12-16 fixed, arriving by another
    road.

    `paidEquivalentUsd` is the whole video either way, which is what makes the saving legible:
    it is what this report would have cost with no seats at all.
    """
    paid_seconds = sum(
        r["end"] - r["start"]
        for r, outcome in zip(records, outcomes, strict=True)
        if not outcome.get("answered_free")
    )
    total_seconds = sum(r["end"] - r["start"] for r in records)
    return {
        "inputTokens": sum(int(o.get("input_tokens") or 0) for o in outcomes),
        "outputTokens": sum(int(o.get("output_tokens") or 0) for o in outcomes),
        "measuredInputTokens": 0,
        "estimatedInputTokens": gemini_file_module.estimate_input_tokens(total_seconds),
        #: Only the paid windows' seconds, and **exactly zero when there were none**.
        #:
        #: Not `estimate_cost_usd(0)`: that is $0.015, the assumed output tokens of one ask,
        #: and an ask that never happened must not be charged for. A wholly free run billing
        #: 1.5 cents is the cap bug of 2026-12-16 arriving by another road -- small per run,
        #: and it fills a $25 ceiling with work nobody paid for.
        "estimatedCostUsd": (
            gemini_file_module.estimate_cost_usd(paid_seconds) if paid_seconds > 0 else 0.0
        ),
        "paidEquivalentUsd": gemini_file_module.estimate_cost_usd(total_seconds),
        "paidWindowSeconds": paid_seconds,
    }


def _finish_seat_windows(
    records: list[dict[str, Any]],
    gateway: Any,
    arm: Any,
    storage: Any,
    uri: Any,
    content_type: str,
    task: Any,
    run_ref: Any,
) -> None:
    """Pay for the windows a seat would not take, store every part, and record the counts.

    Each window is stored as its own analysis file and listed on the run; **the merge happens
    in `functions`**, with `mergeAbsoluteChunks`. Porting that merge to Python would be a
    second implementation of the same behaviour on the other side of a language boundary,
    which is the drift the emitted schema and prompt contracts exist to prevent -- and the
    merge is the step where a double-add would be quietest, since a three-hour report whose
    chapters are an hour out still reads like a report.
    """
    parts: list[dict[str, Any]] = []
    done: list[dict[str, Any]] = []
    free_count = 0

    for index, record in enumerate(records):
        outcome = record["outcome"]
        if outcome is None:
            #: **A deliberate paid call, by us, counted.** The walk reports what it could not
            #: get free and never pays; this is where the money is spent and said so.
            log.info(
                "paying for seat window %.0f-%.0f of %s: %s",
                record["start"],
                record["end"],
                task.video_id,
                record["why_paid"],
            )
            outcome = gemini_file_module.analyze_window_paid(
                gateway,
                arm,
                uri,
                content_type,
                record["start"],
                record["end"],
                task.video_id,
                task.run_id,
                index,
            )

        analysis = outcome["analysis"]
        validate_analysis(analysis)
        path = storage.write_json(
            f"analyses/{task.video_id}/gemini/{task.run_id}.part{index}.json", analysis
        )
        #: The key the finisher put on the outcome, not a second judgement of our own:
        #: `answered_free` is true only when a seat answered, `costUsd` is exactly 0 and there
        #: is no payment row.
        free = bool(outcome.get("answered_free"))
        done.append(outcome)
        free_count += 1 if free else 0
        parts.append(
            {
                "startSeconds": record["start"],
                "endSeconds": record["end"],
                "path": path,
                "whyPaid": record["why_paid"],
                #: **How the seat saw this window**, because `frames` and `file` are not the
                #: same evidence and the report must not present them as one. A contact-sheet
                #: answer counts people and reads motion from stills, so a window answered
                #: that way carries its own caution; a window answered from the file does not.
                #: Recorded per window rather than per run: a long video routinely gets both.
                "way": outcome.get("way"),
                "fps": outcome.get("fps"),
                **bloomwinnow_video.model_claim(
                    outcome.get("route") or bloomwinnow_video.ROUTE_API,
                    outcome.get("seat"),
                    gemini_file_module.MODEL,
                ),
                #: The channel this window was *offered*, which is how
                #: `_seat_identity` tells "a seat said no" from "no seat was asked".
                **_seat_identity(
                    outcome,
                    None if record["why_paid"] else [bloomwinnow_video.CHANNEL_WEB],
                ),
            }
        )

    run_ref.set(
        {
            "stage": "rendering",
            "analysisParts": parts,
            "armVariant": "file",
            "chunkCount": len(parts),
            #: **False unless every planned window was free.** A run that bought two of three
            #: windows did not come free, and saying otherwise where the cap reads it would
            #: book a spend as a saving.
            "answeredFree": free_count == len(parts) and len(parts) > 0,
            "partsFree": free_count,
            "usage": _windows_usage(records, done),
            "error": None,
            "failureKind": None,
        },
        merge=True,
    )
    log.info(
        "arm A-prime analysed %s in %d windows, %d of them free",
        task.video_id,
        len(parts),
        free_count,
    )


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
            #: **Zero only when the gateway says all three things** (see
            #: `answered_free`): a seat answered, `costUsd` is exactly 0, and no
            #: payment row. Anything else, a missing field included, keeps the
            #: estimate, because the cap bounds real money and under-counting it is
            #: the failure that matters.
            #:
            #: The cap reads this field (`budget.spent_this_month_usd`), so a free
            #: report charging the paid rate filled a $25 ceiling with work nobody
            #: paid for -- which defeats moving reports to seats at all.
            "estimatedCostUsd": (
                0.0
                if outcome.get("answered_free")
                else gemini_file_module.estimate_cost_usd(duration)
            ),
            #: The measured estimate, kept whatever the cap is charged, so the saving
            #: can be reported and this change audited. Never dropped.
            "paidEquivalentUsd": gemini_file_module.estimate_cost_usd(duration),
            # Present only on the gateway path: what it billed, against our own
            # estimate. Our estimate stays the one we compare against, because it is
            # the one that has been wrong before and the only pre-flight number this
            # path has — a file has no free measurement.
            **(
                {
                    "bloomwinnowCostUsd": outcome["cost_usd"],
                    "bloomwinnowRatio": outcome["ratio"],
                }
                if "ratio" in outcome
                else {}
            )
    }


def _seat_identity(outcome: dict[str, Any], channel: list[str] | None) -> dict[str, Any]:
    """Who answered this run, in the gateway's own terms.

    `answeredBy` and the seat, beside the `channel` that was OFFERED -- which is not the same
    question and has been confused before. A run whose cap figure is zero should carry the
    evidence for that on the same document, so "was this free, and who made it" needs no
    second system to answer.

    `seat` is taken whole rather than unpacked field by field: it is bloomwinnow's shape
    (`surface`, `mode`, `model`, `site`, `sub`), and a partial copy would quietly lose
    whatever it adds next.
    """
    seat = outcome.get("seat")
    return {
        "answeredBy": outcome.get("answered_by"),
        #: **bloomwinnow's job id, so our record and theirs can be joined.** Added after the
        #: first time it was wanted: confirming that proof job 2's free answer had no payment
        #: row needed their job, and we had never written it anywhere -- not here, not in the
        #: daemon log -- though the code held it. It was recoverable only because `request_id`
        #: is deterministic, which is luck rather than design.
        "gatewayJobId": outcome.get("gateway_job_id"),
        "channelOffered": list(channel) if channel else None,
        "seat": seat if isinstance(seat, dict) else None,
        "answeredFree": bool(outcome.get("answered_free")),
    }


def _record_route(run_ref: Any, outcome: dict[str, Any]) -> None:
    """Record which channel answered, after a subscription seat was offered the file.

    Written for both outcomes on purpose. A run that took the seat is the saving this route
    exists for, and a run that fell over to the paid call is a spend that nobody asked for at
    the moment it happened — and the only place bloomwinnow's reason for it survives is
    `passedOver`. Keeping just the failures would make the route look worse than it is;
    keeping just the successes would hide what it costs.

    `route` comes from the job's `answeredBy`, so this says what happened, not what was
    requested — a distinction that matters precisely when the two disagree.
    """
    route = outcome.get("route")
    run_ref.set({"gatewayRoute": route}, merge=True)
    if route != bloomwinnow_video.ROUTE_SUBSCRIPTION:
        why = "; ".join(
            f"{entry.get('channel')}: {entry.get('why')}"
            for entry in (outcome.get("passed_over") or [])
            if isinstance(entry, dict)
        )
        run_ref.set(
            {
                "gatewayFallback": {
                    "reason": why[:300] or "no subscription seat took the file",
                    "from": bloomwinnow_video.ROUTE_SUBSCRIPTION,
                    "to": bloomwinnow_video.ROUTE_API,
                    "at": firestore.SERVER_TIMESTAMP,
                }
            },
            merge=True,
        )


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

    gateway = _routed(config, db, task, router_bloomwinnow.video_router(config, db))
    eyes_uri = str(url)
    eyes_channel: list[str] | None = None
    eyes_object: str | None = None
    eyes_workdir: Path | None = None
    #: **Why** the seats were not offered, not only that they were not.
    #:
    #: `eyesChannelOffered: false` says "never offered" and stops there, so a window that went
    #: to paid because a download 403'd is indistinguishable in the record from one that went
    #: to paid because the owner's switch is off. Those are an accident and a decision, and
    #: they want different responses. `None` here means the seats *were* offered.
    not_offered_why: str | None = None

    if gateway is not None and bloomwinnow_video.video_sub_enabled(db):
        try:
            eyes_workdir = Path(tempfile.mkdtemp(prefix="vid2lang-eyes-"))
            #: `cookies_from_browser` is NOT passed. A-prime passes it because an age-gated
            #: video is unreachable without the owner's own session and that run got there by
            #: being refused. Here a download failure costs nothing but the paid path we
            #: already have, so reading the owner's cookie jar buys a saving rather than a
            #: capability -- which is not a good enough reason to read it.
            #: Retried, unlike Arm A-prime's download. Here a failure is swallowed and the
            #: window is asked of the **paid** channel, so a transient 403 costs about $0.21
            #: and appears only as a log line -- which is what happened on the first on-sub
            #: run. Measured one failure in three on the same URL minutes apart.
            media = gemini_file_module.download(
                task.video_id, eyes_workdir, url=str(url), attempts=3, purpose="eyes"
            )
            fits, why_not_web = bloomwinnow_video.web_route_reason(
                media.stat().st_size, duration
            )
            if fits:
                eyes_object, eyes_uri, _content_type = gemini_file_module.upload_for_gateway(
                    media, storage_for(config), task.video_id, task.run_id
                )
                eyes_channel = [bloomwinnow_video.CHANNEL_WEB, bloomwinnow_video.CHANNEL_API]
            else:
                not_offered_why = why_not_web
                log.info(
                    "agentic eyes asks the paid channel for %s: %s", task.video_id, why_not_web
                )
        except Exception as error:  # noqa: BLE001 - the paid URL ask is the fallback
            #: A yt-dlp 403, a disk problem, an upload failure -- any of them. The URL ask is
            #: what eyes did before this existed, so the run continues rather than failing,
            #: and the reason is logged because a silent fall to the paid path is the thing
            #: `gatewayRoute` exists to make visible.
            not_offered_why = f"no file: {str(error)[:180]}"
            log.warning(
                "agentic eyes could not make a file for %s (%s); asking the paid channel "
                "about the URL instead",
                task.video_id,
                str(error)[:200],
            )
            eyes_uri = str(url)
            eyes_channel = None

    #: **Asked again before every window, and written as each one lands.** The check above
    #: runs once, on an estimate, and an agentic window is not bounded by its estimate; and
    #: the usage used to be written after the last window, so a run that failed halfway had
    #: billed windows that appeared nowhere. See `eyes_ledger`.
    ledger = EyesLedger(db, run_ref, task.run_id)

    try:
        #: Minted per window rather than once for the run.
        #:
        #: A signed link lives 6 h and cannot be extended once issued, while a window may poll
        #: for up to 3000 s and the windows run one after another -- so one signature covers
        #: only 7 windows at the deadline, and 56 of 240 production videos are longer than
        #: that. **An expired link does not fail, it pays**: the fetch reads as
        #: `refused`/`bad_file` and a refusal goes on to the next channel, which here is the
        #: paid call. Signing is local and free, so this closes the window outright instead of
        #: issuing a longer-lived link to a private video's bytes.
        def _mint() -> str:
            #: `eyes_object` is None when no file was made; eyes is then on the paid URL path
            #: and this is never called, but returning the URL keeps the callable total.
            if eyes_object is None:
                return str(url)
            return storage_for(config).signed_url(eyes_object, hours=6)

        shots, usage, paid_usage = eyes_module.run(
            config.gemini_api_key,
            _mint if eyes_object is not None else eyes_uri,
            duration,
            _user_settings(db)["reportLanguage"],
            #: Stable across re-mints and distinct per run. **Never the signed URL**: it is
            #: ~850 characters, `request_id` truncates at 128, and every window of a run came
            #: out with the same id -- which by contract rejoins the first job, so windows
            #: 2..N would each have been handed window 1's answer.
            uri_key=f"eyes:{task.video_id}:{task.run_id}",
            before_window=ledger.before_window,
            after_window=ledger.after_window,
            on_partial=ledger.on_partial,
            gateway=gateway,
            #: **From Storage, not from the video document.** `videos/{id}.transcript` does
            #: not exist -- the words live behind `transcriptPath` in the bucket, and reaching
            #: for the field returns `None`, `transcript_lines` returns `[]`, and the seat is
            #: told there is no sound. That is the deaf-answer failure arrived at from a
            #: different direction, with nothing raising. A-prime already read it this way.
            #:
            #: Read unconditionally rather than only when a seat is on offer: `analyze_window`
            #: sends it only when the window has a channel, and the switch is re-read per
            #: window, so a run can start paid-only and have seats offered to a later window.
            transcript=storage_for(config).read_transcript(task.video_id),
            #: In Firestore, not only in the log. A lapsed key share makes every run fall back
            #: quietly, and `config/bloomwinnow.video == true` then stops meaning the gateway
            #: is being used — with nothing in a report, a cost or a stage to say so.
            on_gateway_fallback=lambda reason: run_ref.set(
                {
                    "gatewayFallback": {
                        "reason": reason,
                        "from": bloomwinnow_video.ROUTE_API,
                        "to": bloomwinnow_video.ROUTE_DIRECT,
                        "at": firestore.SERVER_TIMESTAMP,
                    }
                },
                merge=True,
            ),
            channel=lambda: eyes_channel_for_window(
                db, eyes_channel is not None, task.video_id or ""
            ),
            on_made_from=lambda windows: run_ref.set(
                {
                    "eyesMadeFrom": windows,
                    #: Whether a subscription seat was OFFERED these windows, which is not the
                    #: same as whether one answered. Without it, a run where every `saw` is
                    #: null is indistinguishable from a run where the seats were never asked
                    #: -- and those are a seat declining and a switch being off, which want
                    #: different responses.
                    "eyesChannelOffered": eyes_channel is not None,
                    #: Set only when they were NOT offered, so its presence is the signal and
                    #: a reader never has to tell "offered" from "we did not record it".
                    "eyesNotOfferedWhy": not_offered_why,
                },
                merge=True,
            ),
        )
    except eyes_module.EyesHeld as held:
        # Over a spend cap, which is a ceiling rather than a verdict: paused, like the budget
        # check above, so the same retry picks it up. Nothing was sent to Google and nothing
        # was spent, so no usage is written.
        run_ref.set(
            {"stage": "paused", "error": str(held), "failureKind": None},
            merge=True,
        )
        log.warning("agentic eyes held for %s: %s", task.video_id, held.reason)
        return
    except eyes_module.EyesError as error:
        if getattr(error, "kind", None) != "content_blocked":
            raise
        # Phase 13's fallback, reached from the gateway's typed refusal instead of Google's
        # own error code. Prohibited content and recitation are not retried: the filter reads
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
    finally:
        #: **After every window, not after each one.** `eyes_module.run` returns only when
        #: every window has reached a terminal state, so this is the first moment the object is
        #: certainly unneeded -- and deleting between windows would break the later ones.
        #:
        #: In a `finally` so it also runs on the held, blocked and raised paths. A leaked
        #: object is a working link to a private video's bytes for as long as the signature
        #: lasts, which is why the failure to delete is logged at error rather than swallowed.
        #: `storage.lifecycle.json` deletes the prefix at a day old, which is a backstop and
        #: not a plan.
        delete_handoff_object(storage_for(config), eyes_object)
        if eyes_workdir is not None:
            shutil.rmtree(eyes_workdir, ignore_errors=True)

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


def eyes_channel_for_window(db: Any, has_file: bool, video_id: str = "") -> list[str] | None:
    """Which channel the next eyes window may be offered to, read fresh.

    Re-read per window rather than per job, because **a switch that cannot stop a job already
    running is not a kill switch**. Eyes used to read `videoSub` once, before the first window,
    so a job past that read kept offering windows to seats for its whole life whatever the
    switch said -- and a 1800 s video is six windows.

    `has_file` is the job's own fact: whether it uploaded a copy for a seat to look at. A job
    that started with the switch off never uploaded anything and is asking Gemini about a
    YouTube URL directly. Turning the switch on mid-job cannot change that, and returning a
    channel would offer a seat a file that does not exist.

    **A failed read falls to `api` and never keeps `web`**, matching `video_sub_enabled`: not
    reaching Firestore must leave paid traffic where it is, never move it onto a seat whose
    state we could not check. It does not raise, either -- a switch read that fails has to leave
    the window somewhere safe rather than end a run that is already part-done.
    """
    if not has_file:
        return None
    try:
        if bloomwinnow_video.video_sub_enabled(db):
            return [bloomwinnow_video.CHANNEL_WEB, bloomwinnow_video.CHANNEL_API]
    except Exception as error:  # noqa: BLE001 - a blip must not end a part-done run
        log.warning(
            "could not re-read videoSub for %s; this window goes to api: %s", video_id, error
        )
    #: The paid leg, with the file already uploaded -- cheaper than re-downloading, and the only
    #: route left once the seats are not on offer.
    return [bloomwinnow_video.CHANNEL_API]


def run_align_captions_task(task: Task, config: Config, db: firestore.Client) -> None:
    """Align one video's seat transcript against its audio, or say why it is not aligned.

    **There is no caller for this yet.** The seat transcripts it aligns come from the audio ask,
    which bloomwinnow has not built, so nothing queues `align_captions` today. The seam is built
    and tested ahead of it deliberately, but it is dead code until
    an audio ask exists, and saying so is more useful than letting it look wired up.
    """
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


def run_gemini_web_reask_task(task: Task, config: Config, db: firestore.Client) -> None:
    """One subscription-seat re-ask for a video the paid route refused on content.

    **The free report is already published when this runs, and this cannot take it away.** A
    successful re-ask writes a `gemini` analysis that supersedes it through
    `latestRunByEngine`, which is the same mechanism a normal retry uses; a failed one leaves
    the free report exactly where it is. That ordering is deliberate: the fallback costs
    nothing and cannot fail, so making a report wait on a seat ask would reproduce the state
    the fallback was built to end -- words on disk and nothing to read.

    Asked on `["web"]` alone. The paid route has already refused this content, so offering it
    `api` would buy the same refusal again.
    """
    run_gemini_file_task(task, config, db, web_only=True)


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
    "gemini_web_reask": run_gemini_web_reask_task,
    "agentic_eyes": run_agentic_eyes_task,
    "eyes_range": run_eyes_range_task,
    "eyes_overview": run_eyes_overview_task,
    "classify_motion": run_classify_motion_task,
    "render_pdf": run_render_pdf_task,
}
