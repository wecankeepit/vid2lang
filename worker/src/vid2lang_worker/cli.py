"""``vid2lang-worker`` — the worker's command line."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from . import __version__
from . import log as logging_setup
from .config import load
from .daemon import Daemon


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vid2lang-worker",
        description="Local worker daemon for vid2lang.",
    )
    parser.add_argument("--version", action="version", version=f"vid2lang-worker {__version__}")
    parser.add_argument("--log-level", default=None, help="DEBUG, INFO, WARNING, ERROR")

    parser.add_argument(
        "--runner",
        choices=("local", "cloud"),
        default=None,
        help=(
            "`cloud` makes this the Cloud Run worker: it takes only tasks aimed at `cloud`, "
            "asks only through the user's own OpenRouter connection, and holds no AI key of "
            "its own. Default: the machine daemon (or VID2LANG_RUNNER)."
        ),
    )

    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="Poll the Firestore queue and run tasks until stopped.")
    run.add_argument(
        "--drain",
        action="store_true",
        help=(
            "Also claim tasks the worker holds back by default: anything queued more "
            "than six hours ago. Stale work costs money and is more often forgotten "
            "than wanted."
        ),
    )
    run.add_argument(
        "--once",
        action="store_true",
        help="Drain the queue and exit rather than polling. For tests and cron-style runs.",
    )
    sub.add_parser("doctor", help="Report what is configured and what is missing, then exit.")
    sub.add_parser(
        "mirror",
        help="Copy every current report to ~/vid2lang/reports and exit.",
    )
    sub.add_parser(
        "backfill-thumbnails",
        help="Give every video and every report a thumbnail source, then exit.",
    )
    heatmaps = sub.add_parser(
        "backfill-heatmaps",
        help="Fetch YouTube's most-replayed graph for videos that have none, then exit.",
    )
    heatmaps.add_argument(
        "--apply",
        action="store_true",
        help="Write. Without it, say which videos would get one and fetch nothing.",
    )
    backfill_pdf = sub.add_parser(
        "backfill-pdfs",
        help="Give every existing report its PDF twin, then exit.",
    )
    backfill_pdf.add_argument(
        "--force",
        action="store_true",
        help="Re-render every PDF, including ones already current. For a stylesheet change.",
    )
    drive = sub.add_parser(
        "drive",
        help="Copy report PDFs into the chosen Google Drive folder.",
    )
    drive_sub = drive.add_subparsers(dest="drive_command", required=True)
    drive_sub.add_parser(
        "folders",
        help="Enumerate Drive folders and publish them for the Settings dropdown.",
    )
    drive_sync_cmd = drive_sub.add_parser(
        "sync",
        help="Copy every report whose Drive copy is missing or out of date.",
    )
    drive_sync_cmd.add_argument(
        "--force",
        action="store_true",
        help="Refresh existing PDF copies in place even when their report run is unchanged.",
    )
    drive_sync_cmd.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Stop after this many uploads. Without it, the whole archive.",
    )
    drive_sub.add_parser("status", help="Say what is and is not in Drive, and why.")
    flatten_cmd = drive_sub.add_parser(
        "flatten",
        help="One-off: move the folder onto the flat naming scheme. Prints the plan by default.",
    )
    # `--apply` rather than `--dry-run`, so the default of a command that renames somebody's
    # files is to say what it would do. A flag you have to remember to pass to stay safe is
    # the wrong way round.
    flatten_cmd.add_argument(
        "--apply",
        action="store_true",
        help="Actually rename. Without it, nothing in Drive or Firestore is touched.",
    )
    flatten_cmd.add_argument(
        "--remove",
        action="append",
        default=[],
        metavar="VIDEO_ID=REASON",
        help="A video whose Drive copies should go entirely. Repeatable. Named one at a time "
        "on purpose: there is no rule that identifies test litter, only a person who "
        "knows where it came from.",
    )
    drive_sub.add_parser(
        "forget",
        help="Delete the published folder list. The chosen folder and the copies stay.",
    )

    grant_cmd = sub.add_parser(
        "grant",
        help="Give an account access, recording who did it and when.",
    )
    grant_cmd.add_argument("email")
    revoke_cmd = sub.add_parser(
        "revoke",
        help="Remove an account's access, recording that too.",
    )
    revoke_cmd.add_argument("email")

    api = sub.add_parser(
        "api",
        help="Talk to the HTTPS API with the key in secrets.env.",
    )
    api_sub = api.add_subparsers(dest="api_command", required=True)

    api_process = api_sub.add_parser(
        "process", help="Create a job for a URL, wait for it, and print the report."
    )
    api_process.add_argument("url")
    api_process.add_argument("--engine", default="gemini")
    api_process.add_argument("--format", default="md", choices=["md", "json"])
    api_process.add_argument("--timeout", type=float, default=3600)

    api_job = api_sub.add_parser("job", help="Show one job.")
    api_job.add_argument("job_id")

    api_video = api_sub.add_parser("video", help="Show one video.")
    api_video.add_argument("video_id")

    api_report = api_sub.add_parser("report", help="Print one report.")
    api_report.add_argument("video_id")
    api_report.add_argument("--engine", default="gemini")
    api_report.add_argument("--format", default="md", choices=["md", "json"])

    api_reports = api_sub.add_parser("reports", help="Search the reports you have.")
    api_reports.add_argument("--query")
    api_reports.add_argument("--channel")
    api_reports.add_argument("--page", type=int, default=1)

    api_search = api_sub.add_parser("search", help="Search captions across YouTube.")
    api_search.add_argument("query")
    api_search.add_argument("--channel-id")

    translations = sub.add_parser(
        "backfill-translations",
        help="Translate titles and descriptions into the owner's report language, then exit.",
    )
    translations.add_argument(
        "--apply",
        action="store_true",
        help="Write and republish. Without it, report what would change and spend nothing.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging_setup.configure(args.log_level)
    try:
        config = load(runner=args.runner)
    except ValueError as error:
        build_parser().error(str(error))
    if config.cloud and args.command != "run":
        # Everything else here is the owner's machine's business (the mirror, Drive, grants,
        # backfills); under the cloud identity it would reach for credentials it must not have.
        build_parser().error("--runner cloud only runs the task loop: use the `run` command")

    if args.command == "doctor":
        return doctor(config)

    if args.command == "backfill-thumbnails":
        return backfill_thumbnails(config)

    if args.command == "backfill-heatmaps":
        return backfill_heatmaps(config, apply=bool(args.apply))

    if args.command == "backfill-pdfs":
        return backfill_pdfs(config, force=bool(args.force))

    if args.command in ("grant", "revoke"):
        return run_access(config, args)

    if args.command == "drive":
        return run_drive(config, args)

    if args.command == "api":
        return run_api(config, args)

    if args.command == "backfill-translations":
        return backfill_translations(config, apply=bool(args.apply))

    if args.command == "mirror":
        from .firestore import client
        from .mirror import sync
        from .storage import storage_for

        log = logging_setup.get("mirror")
        result = sync(client(config), storage_for(config), config.report_mirror)
        log.info("mirror at %s: %s", config.report_mirror, result)
        return 0
    return Daemon(config, drain=bool(getattr(args, "drain", False))).run(
        once=bool(getattr(args, "once", False))
    )


def backfill_heatmaps(config, apply: bool = False) -> int:  # noqa: ANN001 - Config, as below
    """Fetch the most-replayed graph for videos that were ingested before it was captured.

    A backfill rather than a migration, because the data is not ours: it lives on YouTube and
    is fetched fresh. Videos already carrying one are skipped, so this is safe to run twice
    and cheap to run again after a few more videos are added.

    One yt-dlp probe per video, which is a network call each — hence `--apply`, so the default
    is to say how many there are before anybody spends several minutes finding out. Uploads
    and Facebook videos are skipped without asking: they were never on YouTube, and yt-dlp
    truncates a 14-character upload id to 11 and cheerfully asks YouTube about a video that
    has nothing to do with this one.

    A video YouTube has no graph for is recorded as having been asked, not left to be asked
    again on every future run. That is the difference between "no graph" and "not yet
    checked", and without it this command would re-probe the same silent videos forever.
    """
    from . import media as media_module  # noqa: PLC0415 - optional dependency, as elsewhere
    from . import transcript as transcript_module  # noqa: PLC0415
    from .firestore import client

    log = logging_setup.get("backfill")
    db = client(config)

    wanted = []
    for doc in db.collection("videos").stream():
        data = doc.to_dict() or {}
        if data.get("heatmap") is not None or data.get("heatmapCheckedAt"):
            continue
        if media_module.source_for(doc.id, data).is_upload:
            continue
        wanted.append((doc, data))

    if not wanted:
        log.info("every video has been asked already; nothing to do")
        return 0
    if not apply:
        log.info("%d video(s) have no heatmap yet; pass --apply to fetch them", len(wanted))
        return 0

    from datetime import UTC, datetime  # noqa: PLC0415

    found = silent = failed = 0
    for doc, data in wanted:
        try:
            heatmap = transcript_module.fetch_heatmap(doc.id, data.get("url") or None)
        except Exception:  # noqa: BLE001 - one video must not stop the sweep
            # Deliberately *not* marked as checked. A video we could not reach is a video we
            # do not know about, and writing `heatmapCheckedAt` here would turn a private,
            # deleted or temporarily unavailable video into a permanent "YouTube has no graph
            # for this" that no future run would revisit.
            log.warning("could not probe %s; leaving it to be asked again", doc.id)
            failed += 1
            continue
        doc.reference.set({"heatmap": heatmap, "heatmapCheckedAt": datetime.now(UTC)}, merge=True)
        if heatmap:
            found += 1
        else:
            silent += 1

    log.info(
        "%d with a graph, %d YouTube has none for, %d could not be probed",
        found,
        silent,
        failed,
    )
    return 0


def backfill_thumbnails(config) -> int:  # noqa: ANN001 - Config; matches doctor() below
    """Give every existing video a thumbnail source.

    One-off, and safe to run twice: a video that already has one is left alone, so this
    never replaces a stored image with a derived URL. YouTube videos need no download — the
    id is enough to build the public URL — so the seventeen already in the library are
    populated in a single pass with no network calls at all.

    A Facebook video with no stored thumbnail is skipped rather than fetched: its thumbnail
    URL has expired by now, and the right place to get one is the next time the worker has
    the media in front of it.
    """
    from .firestore import client

    log = logging_setup.get("backfill")
    db = client(config)
    updated = skipped = 0
    for doc in db.collection("videos").stream():
        data = doc.to_dict() or {}
        if data.get("thumbnail"):
            skipped += 1
            continue
        if (data.get("platform") or "youtube") != "youtube":
            # Its own thumbnail URL is signed and has expired, so ask the platform for a
            # fresh one and store a copy. Costs a yt-dlp metadata call and no engine time.
            from . import gemini_file
            from . import thumbnail as thumbnail_module
            from .storage import storage_for

            try:
                info = gemini_file.probe(doc.id, data.get("url"))
                stored = thumbnail_module.store(doc.id, info.get("thumbnail"), storage_for(config))
            except Exception:  # noqa: BLE001 - a thumbnail is never worth failing over
                log.warning("could not fetch a thumbnail for %s", doc.id, exc_info=True)
                stored = None
            if stored:
                doc.reference.set({"thumbnail": stored}, merge=True)
                updated += 1
            else:
                skipped += 1
            continue
        doc.reference.set(
            {
                "thumbnail": {
                    "kind": "youtube-cdn",
                    "url": f"https://i.ytimg.com/vi/{doc.id}/mqdefault.jpg",
                }
            },
            merge=True,
        )
        updated += 1

    log.info("backfilled %d video(s); left %d alone", updated, skipped)

    # And then the report documents, which are what the Reports list actually renders from.
    #
    # This half was missing, and the bug it made was invisible from the worker: every video
    # document had a thumbnail, the backfill reported success, and every row on the deployed
    # list showed the placeholder. The list has never read the video documents.
    stamped = untouched = orphaned = 0
    videos: dict[str, dict] = {}
    for doc in db.collection("videos").stream():
        videos[doc.id] = doc.to_dict() or {}

    for doc in db.collection("reports").stream():
        data = doc.to_dict() or {}
        if data.get("thumbnail"):
            untouched += 1
            continue
        video = videos.get(str(data.get("videoId") or ""))
        thumbnail = (video or {}).get("thumbnail")
        if not thumbnail:
            # Nothing to copy. Left alone rather than stamped with a guess: the reader now
            # falls back to the video document, so an empty field is a gap and not a lie.
            orphaned += 1
            continue
        doc.reference.set({"thumbnail": thumbnail}, merge=True)
        stamped += 1

    log.info(
        "stamped %d report(s); %d already had one; %d had no video thumbnail to copy",
        stamped,
        untouched,
        orphaned,
    )
    return 0


def run_access(config, args) -> int:  # noqa: ANN001 - Config and argparse.Namespace
    """`grant` and `revoke`.

    Here rather than in the console because the flag and its provenance have to be written
    together. A hand-written `{allowlisted: true}` works perfectly and leaves no record, which
    is the thing the commit trail existed to prevent — so the tooling should not make the
    unrecorded version the easy one.
    """
    from . import access
    from .firestore import client

    log = logging_setup.get(args.command)
    db = client(config)

    try:
        account = (access.grant if args.command == "grant" else access.revoke)(db, args.email)
    except access.AccessError as error:
        log.error("%s", error)
        return 1

    # Read back rather than reporting what we meant to write.
    fresh = db.collection("users").document(account.uid).get().to_dict() or {}
    stamp = fresh.get("grantedAt") if fresh.get("allowlisted") else fresh.get("revokedAt")
    who = fresh.get("grantedBy") if fresh.get("allowlisted") else fresh.get("revokedBy")
    log.info(
        "%s: allowlisted=%s, by %s at %s",
        fresh.get("email") or account.uid,
        fresh.get("allowlisted"),
        who or "unrecorded",
        stamp.isoformat()[:19] if hasattr(stamp, "isoformat") else "unrecorded",
    )
    return 0


def _report_accounts(log, config) -> None:  # noqa: ANN001 - Logger and Config
    """Who owns this deployment, and who can see it.

    Here because the answer used to be a commit. Access was granted by editing
    `ALLOWLIST_EMAILS` and deploying, so "who can see this, and since when" was answerable
    from a git log — and that was one of the arguments for doing it that way. Granting in
    Firestore instead keeps other people's email addresses out of a repository's permanent
    history, but it takes the record away, so the record has to be somewhere. It is here.

    Emails are printed because this is the owner's own machine, run by hand, and a list of
    accounts with no way to tell which person each one is would not answer the question it
    exists for. That is a different thing from writing them into a log on a schedule.
    """
    from . import owner as owner_module
    from .firestore import client

    try:
        db = client(config)
    except Exception:  # noqa: BLE001 - doctor reports, it does not fail
        log.info("accounts       (no Firestore credentials)")
        return

    try:
        uid, _ = owner_module.owner(db)
        log.info("owner          %s", uid)
    except Exception as error:  # noqa: BLE001
        # The loud failure this flag exists to produce. Worth saying at the top of `doctor`
        # rather than discovering it when a spend cap silently stops being enforced.
        log.warning("owner          NOT RESOLVED — %s", error)

    try:
        from . import access

        rows, denied = [], []
        for data in access.accounts(db):
            name = f"{data.get('email') or data['uid']}{' [owner]' if data.get('owner') else ''}"
            if data.get("allowlisted"):
                at = data.get("grantedAt")
                when = at.isoformat()[:19] if hasattr(at, "isoformat") else "unrecorded"
                rows.append(f"{name}  granted {when} by {data.get('grantedBy') or 'unrecorded'}")
            else:
                # Listed too. "Why can this person no longer see anything" is the question
                # the revocation record exists for, and an account that is simply absent from
                # the output cannot answer it.
                at = data.get("revokedAt")
                when = at.isoformat()[:19] if hasattr(at, "isoformat") else None
                denied.append(
                    f"{name}  revoked {when} by {data.get('revokedBy')}"
                    if when
                    else f"{name}  never granted"
                )
        log.info("allowlisted    %d account(s)", len(rows))
        for row in rows:
            log.info("               %s", row)
        if denied:
            log.info("no access      %d account(s)", len(denied))
            for row in denied:
                log.info("               %s", row)
    except Exception:  # noqa: BLE001
        log.warning("allowlisted    could not be read", exc_info=True)


def backfill_pdfs(config, force: bool = False) -> int:  # noqa: ANN001 - Config, as above
    """Give every report already in the archive its PDF twin.

    Done here rather than by queueing a task apiece for two reasons. It is a one-off over a
    corpus that already exists, so there is nothing to coordinate; and the queue is the path
    a *new* report takes, where a PDF competing with a Whisper run for the same two worker
    threads would put a transcript behind a formatting job.

    Safe to run twice. A report whose `pdfRunId` already matches its `runId` is left alone,
    so a second pass costs one Firestore read per report and no rendering. `--force` is for
    the case where the stylesheet changed and every twin is stale in a way no field records.
    """
    from . import pdf as pdf_module
    from .firestore import client
    from .storage import storage_for

    log = logging_setup.get("backfill-pdf")

    why = pdf_module.unavailable()
    if why:
        log.error("cannot render PDFs: %s", why)
        return 1

    db = client(config)
    store = storage_for(config)
    made = current = failed = 0

    for doc in db.collection("reports").stream():
        data = doc.to_dict() or {}
        run_id = str(data.get("runId") or "")
        engine = str(data.get("engine") or "")
        video_id = str(data.get("videoId") or doc.id.rsplit("_", 1)[0])

        if not force and data.get("pdfPath") and data.get("pdfRunId") == run_id:
            current += 1
            continue

        # `latestStoragePath` rather than `storagePath`: they name the same bytes for the
        # current run, and the alias is the one that exists for every report ever written —
        # including any whose per-run object was cleaned up.
        source = str(data.get("latestStoragePath") or data.get("storagePath") or "")
        try:
            markdown = store.read_text(source) if source else None
            if markdown is None:
                raise FileNotFoundError(source or f"no storage path on {doc.id}")

            title = data.get("titleTranslated") or data.get("title") or video_id
            rendered = pdf_module.render_pdf(
                markdown, title=str(title), thumbnail=pdf_module.report_thumbnail(data, store)
            )

            run = run_id or "latest"
            pdf_path = f"reports/{video_id}/{engine}/{run}.pdf"
            latest_path = f"reports/{video_id}/{engine}/latest.pdf"
            for path in (pdf_path, latest_path):
                store.write_bytes(path, rendered.data, "application/pdf")

            doc.reference.update(
                {
                    "pdfPath": pdf_path,
                    "latestPdfPath": latest_path,
                    "pdfRunId": run,
                    "pdfContentHash": pdf_module.content_hash(rendered.data),
                },
                option=db.write_option(last_update_time=doc.update_time),
            )
            made += 1
            log.info("%s %s: %s", video_id, engine, rendered)
        except Exception:  # noqa: BLE001 - one unrenderable report must not end the pass
            failed += 1
            log.warning("could not make a PDF for %s", doc.id, exc_info=True)

    log.info("made %d PDF(s); %d already current; %d failed", made, current, failed)
    # A failure here is worth a non-zero exit: this is run by hand, and "48 reports, 3 of
    # them silently without a PDF" is exactly the result somebody would not notice.
    return 1 if failed else 0


def run_drive(config, args) -> int:  # noqa: ANN001 - Config and argparse.Namespace
    """The `drive` subcommands.

    Separate from the daemon's own sweep so the first pass over an existing archive — which
    is a few hundred uploads — is something a person starts deliberately, rather than
    something that happens the first time the worker is restarted after a folder is chosen.
    """
    from . import drive_sync
    from .firestore import client
    from .google_auth import unavailable
    from .storage import storage_for

    log = logging_setup.get("drive")

    why = unavailable()
    if why:
        log.error("Drive is not reachable from this machine: %s", why)
        return 1

    db = client(config)

    if args.drive_command == "folders":
        count = drive_sync.publish_folders(db)
        if not count:
            log.error("no folders published; the Settings page will say why")
            return 1
        log.info("the Settings dropdown now has %d folder(s)", count)
        return 0

    if args.drive_command == "forget":
        removed = drive_sync.forget_folders(db)
        log.info(
            "folder list %s",
            "removed" if removed else "was not there",
        )
        return 0

    if args.drive_command == "flatten":
        from . import drive_migrate

        found = drive_sync.owner(db)
        if not found:
            log.error("no user document, so there is no Drive folder to flatten")
            return 1
        _, user = found
        folder_id = ((user.get("settings") or {}).get("driveFolderId") or "").strip()
        if not folder_id:
            log.error("no folder has been chosen, so there is nothing to flatten")
            return 1

        remove: dict[str, str] = {}
        for pair in args.remove:
            video_id, _, reason = pair.partition("=")
            if not (video_id and reason):
                log.error("--remove takes VIDEO_ID=REASON, and the reason is not optional")
                return 1
            remove[video_id] = reason

        ready = drive_migrate.build(db, remove=remove)
        log.info(
            "plan: %d renames, %d removals, %d neither, runnable=%s",
            len(ready.renames),
            len(ready.removals),
            len(ready.skipped),
            ready.runnable,
        )
        for row in ready.skipped:
            log.info("  no action for %s/%s: %s", row.video_id, row.engine, row.reason)
        for name, ids in ready.contested.items():
            log.info("  %d videos wanted %r; all of them take the longer form", len(ids), name)

        outcome = drive_migrate.flatten(db, folder_id, ready, apply=bool(args.apply))
        log.info("%s", outcome)
        if outcome.stopped:
            # Deliberately a failure exit. A migration that stopped in the middle and
            # returned 0 is one nobody looks at again.
            return 1
        if not args.apply:
            log.info("nothing was touched; pass --apply to run it")
            return 0

        # Folders last, and only after the removals have drained: a superseded file still
        # sitting in a channel folder makes that folder non-empty, and it would be kept for
        # a reason that has already been fixed.
        drained = drive_sync.process_deletions(db)
        log.info("drained %d trash request(s)", drained)
        tidied = drive_migrate.remove_empty_folders(db, folder_id, outcome.parents_left, apply=True)
        log.info("%s", tidied)
        return 0

    if args.drive_command == "status":
        found = drive_sync.owner(db)
        if not found:
            log.error("no user document")
            return 1
        _, user = found
        settings = user.get("settings") or {}
        folder = settings.get("driveFolderId")
        # The chosen folder's path is printed, and the published list's paths never are.
        # The distinction is not pedantry: this is one folder the owner picked, printed
        # because they ran a command asking where reports go. The list is a copy of their
        # whole filing, written on a schedule, which is a different thing to put in a log.
        log.info(
            "folder         %s",
            f"{settings.get('driveFolderPath') or '(unnamed)'} [{folder}]"
            if folder
            else "(none chosen; nothing is being copied)",
        )

        synced = behind = no_pdf = parked = 0
        reasons: list[str] = []
        for doc in db.collection("reports").stream():
            data = doc.to_dict() or {}
            run_id = data.get("runId")
            if data.get("driveFileId") and data.get("driveSyncedRunId") == run_id:
                synced += 1
            elif not (data.get("pdfPath") and data.get("pdfRunId") == run_id):
                no_pdf += 1
            else:
                behind += 1
            if data.get("driveError"):
                parked += 1
                if len(reasons) < 3:
                    reasons.append(f"{doc.id}: {data['driveError']}")

        log.info("in drive       %d", synced)
        log.info("waiting        %d", behind)
        log.info("no pdf yet     %d", no_pdf)
        log.info("parked         %d", parked)
        for reason in reasons:
            log.warning("  %s", reason)
        return 0

    result = drive_sync.sync(db, storage_for(config), limit=args.limit, force=args.force)
    log.info("drive: %s", result)
    # Non-zero on failure for the same reason the PDF backfill is: "a few of them silently
    # missing" is exactly the outcome nobody notices.
    return 1 if result.failed else 0


def doctor(config) -> int:  # noqa: ANN001 - Config, but keeping the import surface small
    log = logging_setup.get("doctor")
    log.info("worker id      %s", config.worker_id)
    log.info("project        %s", config.project_id)
    log.info("config dir     %s", config.config_dir)
    log.info(
        "secrets file   %s%s",
        config.secrets_file,
        "" if config.secrets_file.is_file() else "  (missing)",
    )
    log.info("service acct   %s", config.service_account or "(none found)")
    log.info("report mirror  %s", config.report_mirror)
    log.info("twelve labs    %s", "set" if config.twelvelabs_api_key else "(unset)")
    log.info("gemini         %s", "set" if config.gemini_api_key else "(unset)")
    log.info(
        "browser cookies %s",
        config.cookies_from_browser or "(off; only needed for age-gated videos)",
    )

    from . import pdf as pdf_module

    why = pdf_module.unavailable()
    log.info("pdf twins      %s", "ready" if why is None else f"unavailable — {why}")

    from .google_auth import GOG_ACCOUNT
    from .google_auth import unavailable as drive_unavailable

    why = drive_unavailable()
    log.info(
        "drive          %s",
        f"gog, {GOG_ACCOUNT}" if why is None else f"unavailable — {why}",
    )

    _report_accounts(log, config)

    # How often Gemini refuses content outright. Printed here because it is the number that
    # decides whether a second vendor ever gets built, and a number nobody can find is a
    # number nobody uses — `content_blocked` is otherwise only visible by querying Firestore
    # by hand. Never fatal: `census` swallows its own failure and returns an empty count.
    from .content_blocks import census, unreadable_transcripts
    from .firestore import client as firestore_client

    try:
        client = firestore_client(config)
        log.info("content blocks  %s", census(client).summary())
        # Louder than the others on purpose: a transcript the functions cannot parse means
        # the reports for that video are silently stale, which looks finished.
        unreadable = unreadable_transcripts(client)
        if unreadable.total:
            log.warning("unreadable txt  %s", unreadable.summary())
            for video_id in unreadable.video_ids:
                log.warning("                   %s", video_id)
        else:
            log.info("unreadable txt  none")
    except Exception:  # noqa: BLE001 - doctor reports, it does not fail
        log.warning("content blocks  (could not be read)")

    problems = config.problems
    if not problems:
        log.info("no problems found")
        return 0
    for problem in problems:
        log.warning("%s", problem)
    return 0


if __name__ == "__main__":
    sys.exit(main())


def backfill_translations(config, apply: bool = False) -> int:  # noqa: ANN001 - Config
    """Give existing videos a title and description in the owner's report language.

    A one-off, because the alternative is re-rendering the whole corpus to pick up a feature
    most of it does not need: only videos whose metadata is in another language change at
    all, and on this corpus that is one video out of thirty-one.

    Nothing is re-rendered directly. Each changed video gets its `transcriptUpdatedAt`
    touched, which is the signal `onTranscriptReady` already watches.

    That signal alone is not enough, and finding out why is worth writing down. The re-render
    guard compares a fingerprint **of the transcript**, and a translated title lives on the
    video document — so the transcript is byte-identical, the fingerprint matches, and
    `upgradeOne` returns early having done nothing. The trigger would fire and the report
    would not change. So the render markers are cleared on the latest run of each engine for
    the videos that actually changed, which is the same state a run written before the
    fingerprint existed is in, and which that path already treats as "render this".

    Defaults to a dry run. This spends money, and a backfill that starts spending because
    someone typed the obvious command is a backfill with the wrong default.
    """
    from datetime import UTC, datetime

    from .firestore import client
    from .translate import Translator, needs_translation, primary_language

    log = logging_setup.get("backfill")
    if not config.gemini_api_key:
        log.error("no Gemini key configured; cannot translate")
        return 1

    db = client(config)
    target = _report_language(db)
    key = primary_language(target)
    log.info("report language is %s%s", target, "" if apply else "  (dry run, --apply to write)")

    # Phase 16 deliberately leaves this one on Gemini. It is a bulk backfill over the whole
    # videos collection, and every ask on bloomwinnow spends one of the key's daily runs
    # (§15.2, 300 of them): a single pass over 240 videos would exhaust a day's ceiling before
    # it finished and hold the rest, which is the opposite of what a backfill wants. Production
    # metadata translation goes through the gateway in translateText.ts; this is a developer
    # command run by hand.
    translator = Translator(config.gemini_api_key, target=target)
    changed = skipped = failed = 0

    for doc in db.collection("videos").stream():
        data = doc.to_dict() or {}
        title = str(data.get("title") or "")
        description = str(data.get("description") or "")
        language = data.get("titleLanguage") or data.get("descriptionLanguage")

        # No stored language means nobody has looked. Detect it from the title rather than
        # guessing, and leave the video alone if it still cannot be told.
        if not language and title:
            language = _detect(translator, title)
        if not needs_translation(language, target):
            skipped += 1
            continue
        if (data.get("titleTranslations") or {}).get(key):
            skipped += 1
            continue

        log.info("%s: %s -> %s  %s", doc.id, language, target, title[:48])
        if not apply:
            changed += 1
            continue

        update: dict = {"titleLanguage": language}
        try:
            if title:
                update[f"titleTranslations.{key}"] = {
                    "text": _translate_one(translator, title, target),
                    "model": translator.model,
                    "translatedAt": datetime.now(UTC),
                }
            if description:
                update["descriptionLanguage"] = language
                update[f"descriptionTranslations.{key}"] = {
                    "text": _translate_one(translator, description, target),
                    "model": translator.model,
                    "translatedAt": datetime.now(UTC),
                }
        except Exception:  # noqa: BLE001 - one video must not stop the backfill
            log.warning("could not translate %s", doc.id, exc_info=True)
            failed += 1
            continue

        # The republish signal, and the reason it needs help: see the docstring.
        update["transcriptUpdatedAt"] = datetime.now(UTC)
        doc.reference.update(update)
        _clear_render_markers(doc.reference, data)
        changed += 1

    log.info(
        "%s %d video(s); left %d alone; %d failed",
        "translated and republished" if apply else "would translate",
        changed,
        skipped,
        failed,
    )
    return 0


def _report_language(db) -> str:  # noqa: ANN001 - firestore.Client
    from .translate import DEFAULT_TARGET_LANGUAGE

    try:
        # The owner's, and forced rather than chosen: one shared library means a report is
        # rendered once and stored once, so a per-user language cannot exist without
        # per-user renders.
        from . import owner as owner_module

        value = owner_module.settings(db).get("reportLanguage")
        if isinstance(value, str) and value.strip():
            return value.strip()
    except Exception:  # noqa: BLE001 - a settings lookup must not stop the command
        pass
    return DEFAULT_TARGET_LANGUAGE


def _detect(translator, text: str) -> str | None:  # noqa: ANN001 - Translator
    """The language of a title, asked of the model.

    Script is not language — Chinese and Japanese share characters, and Latin script could be
    any of thirty languages — so this asks rather than inferring. `und` means leave it alone.
    """
    from google.genai import types

    try:
        response = translator.client.models.generate_content(
            model=translator.model,
            contents=text[:1000],
            config=types.GenerateContentConfig(
                system_instruction=(
                    "Identify the language of the text. Reply with only its BCP-47 primary "
                    "subtag, lowercase. If the text carries no language (a bare name, a "
                    "number, an emoji), reply with und."
                ),
                temperature=0.0,
            ),
        )
    except Exception:  # noqa: BLE001 - an undetectable title is left alone
        return None
    from .translate import primary_language

    code = primary_language((getattr(response, "text", "") or "").strip())
    return None if not code or code == "und" else code


def _translate_one(translator, text: str, target: str) -> str:  # noqa: ANN001 - Translator
    """One short string, translated. Titles and descriptions, not transcripts."""
    from google.genai import types

    from .translate import language_name

    response = translator.client.models.generate_content(
        model=translator.model,
        contents=f"Translate into {language_name(target)}:\n\n{text}",
        config=types.GenerateContentConfig(
            system_instruction=(
                "You translate short pieces of text from video metadata. Return only the "
                "translation, with no preamble, no quotation marks around it and no notes. "
                "Preserve names, brands, handles, hashtags and URLs exactly as they appear. "
                "Keep the register and the line breaks of the original."
            ),
            temperature=0.0,
        ),
    )
    return (getattr(response, "text", "") or "").strip() or text


def _clear_render_markers(video_ref, data: dict) -> None:  # noqa: ANN001 - DocumentReference
    """Make the latest run of each engine look un-rendered, so the report is drawn again.

    Only the latest run per engine, because those are the ones `onTranscriptReady` upgrades;
    clearing the markers on historical runs would invite re-renders of reports nobody reads
    and that the compare view deliberately keeps as they were.
    """
    for run_id in (data.get("latestRunByEngine") or {}).values():
        if not run_id:
            continue
        video_ref.collection("runs").document(str(run_id)).update(
            {"transcriptFingerprintAtRender": None, "transcriptSourceAtRender": None}
        )


def run_api(config, args) -> int:  # noqa: ANN001 - Config and argparse.Namespace
    """`vid2lang api …` — the CLI over the HTTPS API.

    Deliberately not a second implementation of anything: every subcommand is one request,
    and `process` is the two-step a person actually wants (create, wait, print) rather than
    a new operation. The point is that the README can show one line and the reader can see
    which endpoint it hits.
    """
    import json as json_module

    from .api_client import ApiClient, ApiClientError

    log = logging_setup.get("api")
    try:
        client = ApiClient(config.api_key or "", base_url=config.api_base_url)
    except ApiClientError as error:
        log.error("%s", error)
        return 2

    def emit(value) -> int:  # noqa: ANN001 - whatever the endpoint returned
        print(json_module.dumps(value, indent=2, ensure_ascii=False))
        return 0

    try:
        if args.api_command == "process":
            created = client.create_job([args.url])
            log.info("job %s: %d video(s)", created["jobId"], len(created.get("videoIds") or []))
            client.wait_for_job(created["jobId"], timeout_seconds=args.timeout)
            for video_id in created.get("videoIds") or []:
                report = client.report(video_id, engine=args.engine, fmt=args.format)
                if args.format == "md":
                    # The report itself on stdout, so it can be piped into a file or a pager.
                    print(report["markdown"])
                else:
                    emit(report)
            return 0

        if args.api_command == "job":
            return emit(client.job(args.job_id))
        if args.api_command == "video":
            return emit(client.video(args.video_id))
        if args.api_command == "report":
            report = client.report(args.video_id, engine=args.engine, fmt=args.format)
            if args.format == "md":
                print(report["markdown"])
                return 0
            return emit(report)
        if args.api_command == "reports":
            return emit(client.reports(query=args.query, channel=args.channel, page=args.page))
        if args.api_command == "search":
            return emit(client.search(args.query, channel_id=args.channel_id))
    except ApiClientError as error:
        # The server's own code and message, not a paraphrase. A caller debugging a 403
        # wants to know it was `forbidden` and not `unauthenticated`.
        log.error("%s%s", f"[{error.code}] " if error.code else "", error)
        return 1

    log.error("unknown api subcommand %r", args.api_command)
    return 2
