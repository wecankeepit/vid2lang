"""The cloud worker (multi-user stage 4): who it is, what it takes, and what it may never touch.

`--runner cloud` is the same deterministic code packaged for Cloud Run. What is proven here is
the fence around it, because every one of these is a way a cloud instance could end up spending
the owner's money or running a task that belongs on the owner's machine:

* it takes tasks aimed at `cloud` and nothing else (a task that names no runner is the mini's);
* it holds no AI key and no key file whatever the environment says;
* its only inference is the user's own OpenRouter connection, never the owner's seats;
* it does none of the machine's housekeeping, and writes no liveness document that would make
  the planner think the mini is up;
* a follow-up it queues goes to the same runner and the same user.

Nothing here reaches the network or a real project.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from openrouter_fakes import FakeDb
from test_queue_claim import FakeQueue, FakeSnapshot, aimed
from test_routing import BLOOM_CONN, NOW, OR_CONN, OWNER, given_router, world

from vid2lang_worker import audio_transcript as at
from vid2lang_worker import cli, config, daemon, queue, routing, storage, tasks
from vid2lang_worker import router as r
from vid2lang_worker import transcript as transcript_module

AMBIENT = {
    "GEMINI_API_KEY": "ambient-gemini",
    "BLOOMWINNOW_KEY": "ambient-bloom",
    "TWELVELABS_API_KEY": "ambient-twelve",
    "VID2LANG_GEMINI_API_KEY": "override-gemini",
}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A config directory holding every credential a mini would have, and an environment full
    of AI keys."""
    secrets = tmp_path / "secrets.env"
    secrets.write_text(
        "GEMINI_API_KEY=file-gemini\nBLOOMWINNOW_KEY=file-bloom\nTWELVELABS_API_KEY=file-twelve\n",
        encoding="utf-8",
    )
    (tmp_path / "service-account.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("VID2LANG_SECRETS", str(secrets))
    for name in ("GOOGLE_APPLICATION_CREDENTIALS", "VID2LANG_SERVICE_ACCOUNT",
                 "VID2LANG_MACHINE_ID", "VID2LANG_RUNNER", "VID2LANG_CONCURRENCY"):
        monkeypatch.delenv(name, raising=False)
    for name, value in AMBIENT.items():
        monkeypatch.setenv(name, value)
    return tmp_path


# ----------------------------------------------------------------------------- the config


class TestTheCloudConfig:
    def test_the_default_is_still_the_mini(self, env: Path) -> None:
        mini = config.load(env)
        assert (mini.cloud, mini.runner) == (False, None)
        assert mini.gemini_api_key and mini.bloomwinnow_key and mini.twelvelabs_api_key
        assert mini.service_account == env / "service-account.json"

    def test_cloud_holds_no_ai_key_whatever_the_file_or_the_shell_say(self, env: Path) -> None:
        cloud = config.load(env, runner="cloud")
        assert cloud.runner == "cloud" and cloud.cloud
        assert cloud.gemini_api_key is None
        assert cloud.bloomwinnow_key is None
        assert cloud.twelvelabs_api_key is None

    def test_cloud_never_reads_a_key_file_even_a_stray_one(
        self, env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("VID2LANG_SERVICE_ACCOUNT", str(env / "service-account.json"))
        cloud = config.load(env, runner="cloud")
        assert cloud.service_account is None
        assert cloud.can_claim_tasks, "its identity is the one Cloud Run attaches"
        assert cloud.problems == []

    def test_a_cloud_config_does_not_repr_a_key(self, env: Path) -> None:
        assert "ambient" not in repr(config.load(env, runner="cloud"))

    def test_the_environment_can_choose_cloud_and_the_flag_wins(
        self, env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("VID2LANG_RUNNER", "cloud")
        assert config.load(env).cloud
        assert not config.load(env, runner="local").cloud

    @pytest.mark.parametrize("bad", ["CLOUD2", "local:x", "cloud:run-1"])
    def test_anything_else_is_refused(self, env: Path, bad: str) -> None:
        with pytest.raises(ValueError, match="local or cloud"):
            config.load(env, runner=bad)

    def test_a_cloud_instance_has_no_machine_id(
        self, env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("VID2LANG_MACHINE_ID", "laptop")
        with pytest.raises(ValueError, match="machine id"):
            config.load(env, runner="cloud")
        assert config.load(env).runner == "local:laptop", "the local daemon is unchanged"

    def test_concurrency_is_a_deployment_fact(
        self, env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert config.load(env, runner="cloud").cloud_concurrency == 1
        monkeypatch.setenv("VID2LANG_CONCURRENCY", "3")
        assert config.load(env, runner="cloud").cloud_concurrency == 3
        monkeypatch.setenv("VID2LANG_CONCURRENCY", "0")
        assert config.load(env, runner="cloud").cloud_concurrency == 1

    def test_the_cli_refuses_the_machines_own_commands_under_the_cloud_identity(
        self, env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("VID2LANG_SECRETS", str(env / "secrets.env"))
        monkeypatch.setattr(config, "DEFAULT_CONFIG_DIR", env)
        for command in ("doctor", "mirror", "backfill-thumbnails"):
            with pytest.raises(SystemExit) as stop:
                cli.main(["--runner", "cloud", command])
            assert stop.value.code == 2, command


# ------------------------------------------------------------------------------ the claim


class TestWhatTheCloudClaims:
    def test_it_takes_a_task_aimed_at_it(self) -> None:
        q = FakeQueue(aimed(("t1", "cloud")), claimable={"t1"}, runner="cloud")
        assert q.claim(types=("render_pdf",)).task_id == "t1"

    @pytest.mark.parametrize("named", [None, "local:laptop", "cloud:run-1", "Cloud", ""])
    def test_it_leaves_everything_else_pending_and_never_tries_it(self, named: str | None) -> None:
        q = FakeQueue(aimed(("t1", named)), claimable={"t1"}, runner="cloud")
        assert q.claim(types=("render_pdf",)) is None
        assert q.attempted == []

    def test_a_task_that_names_no_runner_is_the_minis_and_stays_the_minis(self) -> None:
        """The line that keeps every task written before multi-user off the cloud."""
        q = FakeQueue(aimed(("old", None), ("mine", "cloud")), claimable={"old", "mine"},
                      runner="cloud")
        assert q.claim(types=("render_pdf",)).task_id == "mine"
        assert q.attempted == ["mine"]

    @pytest.mark.parametrize("runner", [None, "local:laptop"])
    def test_a_machine_never_takes_a_cloud_task(self, runner: str | None) -> None:
        q = FakeQueue(aimed(("t1", "cloud")), claimable={"t1"}, runner=runner)
        assert q.claim(types=("render_pdf",)) is None
        assert q.attempted == []

    def test_the_claim_transaction_checks_it_again(self) -> None:
        """Between the scan and the claim a task could be re-aimed; the transaction rechecks."""
        assert queue.runner_may_claim({"runner": "cloud"}, "cloud")
        assert not queue.runner_may_claim({}, "cloud")
        assert not queue.runner_may_claim({"runner": "local:a"}, "cloud")
        assert not queue.runner_may_claim({"runner": "cloud"}, None)

    def test_a_claimed_task_carries_its_runner_and_user(self) -> None:
        snapshot = FakeSnapshot("t1", {"type": "transcript", "runner": "cloud", "uid": "u1",
                                       "payload": {}})
        task = queue.Task.from_doc(snapshot)  # type: ignore[arg-type]
        assert (task.runner, task.uid) == ("cloud", "u1")
        bare = queue.Task.from_doc(FakeSnapshot("t2", {"type": "transcript"}))  # type: ignore[arg-type]
        assert (bare.runner, bare.uid) == (None, None)


class TestFollowUpsStayWhereTheyBelong:
    """A follow-up with no runner would be claimed by the mini and run on the owner's seats, for
    a task that belongs to someone else."""

    class Recorder:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def __call__(self, *_a: Any, **_k: Any) -> TestFollowUpsStayWhereTheyBelong.Recorder:
            return self

        def enqueue(self, task_type: str, **kw: Any) -> str:
            self.calls.append({"type": task_type, **kw})
            return "new"

    def test_enqueue_writes_runner_and_uid_only_when_given(self) -> None:
        written: dict[str, Any] = {}

        class Doc:
            id = "n1"

            def set(self, body: dict[str, Any]) -> None:
                written.update(body)

        class Tasks:
            def document(self) -> Doc:
                return Doc()

        q = queue.TaskQueue.__new__(queue.TaskQueue)
        q.tasks = Tasks()  # type: ignore[assignment]
        q.enqueue("transcript", video_id="v")
        assert "runner" not in written and "uid" not in written, "the mini's tasks are unchanged"
        written.clear()
        q.enqueue("transcript", video_id="v", runner="cloud", uid="u1")
        assert (written["runner"], written["uid"]) == ("cloud", "u1")

    def test_a_requeued_download_goes_to_the_same_runner_and_user(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        recorder = self.Recorder()
        monkeypatch.setattr(tasks.queue, "TaskQueue", recorder)
        task = bare_task(runner="local:laptop")
        failure = transcript_module.AudioDownloadFailed("transcription_failed", "403")
        assert tasks.requeue_after_download_failure(task, SimpleConfig(), failure)
        assert recorder.calls[0]["runner"] == "local:laptop"
        assert recorder.calls[0]["uid"] == "u1"

    def test_the_cloud_does_not_requeue_a_download_failure_it_says_so(self) -> None:
        task = bare_task(runner="cloud")
        failure = transcript_module.AudioDownloadFailed("transcription_failed", "403")
        assert not tasks.requeue_after_download_failure(task, SimpleConfig(cloud=True), failure)


def bare_task(runner: str | None) -> queue.Task:
    return queue.Task(
        "t1", "transcript", video_id="v", job_id=None, run_id=None, payload={}, uid="u1",
        runner=runner,
    )


class SimpleConfig:
    def __init__(self, cloud: bool = False) -> None:
        self.cloud = cloud


# ----------------------------------------------------------------------------- the daemon


def cloud_daemon(env: Path) -> daemon.Daemon:
    return daemon.Daemon(config.load(env, runner="cloud"))


class TestTheDaemonInCloudMode:
    def test_it_claims_only_what_it_can_do_on_openrouter(self, env: Path) -> None:
        assert cloud_daemon(env).claimable_types() == (
            "transcript", "eyes_range", "eyes_overview")
        assert daemon.CLOUD_TASK_TYPES == ("transcript", "eyes_range", "eyes_overview")
        # What still needs the owner's key, a seat or the owner's machine stays out.
        assert not {"gemini_file_analyze", "gemini_web_reask", "agentic_eyes",
                    "classify_motion", "render_pdf", "align_captions"} & set(
            daemon.CLOUD_TASK_TYPES)
        assert set(daemon.CLOUD_TASK_TYPES) <= set(tasks.HANDLERS)
        assert daemon.Daemon(config.load(env)).claimable_types() == tuple(tasks.HANDLERS)

    def test_its_concurrency_is_the_deployments_not_the_owners_setting(self, env: Path) -> None:
        d = cloud_daemon(env)
        d.queue = object()  # type: ignore[assignment]  # reading the owner's settings would raise
        assert d.concurrency() == 1

    def test_it_does_none_of_the_machines_housekeeping(
        self, env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No mirror, no Drive, no interim captions, no liveness document.

        One chore stays: returning a dead instance's claimed task to pending, once at start.
        """
        calls: list[str] = []

        class Db:
            def collection(self, name: str) -> Any:
                calls.append(f"collection:{name}")
                raise AssertionError(f"the cloud touched {name}")

        class Q:
            db = Db()

            def __init__(self, *_a: Any) -> None:
                pass

            def claim(self, *_a: Any, **_k: Any) -> None:
                calls.append("claim")

            def release_stale(self) -> int:
                calls.append("release_stale")
                return 0

            def pending(self) -> list[Any]:
                calls.append("pending")
                return []

        monkeypatch.setattr(daemon, "TaskQueue", Q)
        monkeypatch.setattr(daemon, "client", lambda _c: object())
        d = cloud_daemon(env)
        for name in ("sweep_mirror", "sweep_drive", "sweep_interims", "report_queue"):
            monkeypatch.setattr(d, name, lambda n=name: calls.append(n))
        assert d.run(once=True) == 0
        assert calls == ["release_stale", "claim"]


# ------------------------------------------------------------------------------ routing


class TestRoutingUnderTheCloud:
    cfg = SimpleConfig(cloud=True)

    def test_it_never_uses_the_owners_seats_even_when_handed_them(self) -> None:
        given, bloom = given_router()
        db = world({**OWNER, "connections": {"openrouter": OR_CONN}}, "owner-uid")
        got = routing.router_for(self.cfg, db, given, uid="owner-uid", now=NOW)
        assert got is not None and got.route == "openrouter"
        assert got.backend_named("bloomwinnow") is None
        assert bloom.asked == 0

    def test_an_owner_with_only_seats_gets_no_router_rather_than_their_own_seats(self) -> None:
        given, _ = given_router()
        assert routing.router_for(self.cfg, world(OWNER, "owner-uid"), given, now=NOW) is None

    def test_a_user_it_cannot_read_gets_no_router_rather_than_the_given_one(self) -> None:
        given, _ = given_router()
        assert routing.router_for(self.cfg, world(None), given, uid="ghost", now=NOW) is None

    def test_a_bloomwinnow_only_user_gets_nothing_in_the_cloud(self) -> None:
        db = world({"connections": {"bloomwinnow": BLOOM_CONN}})
        assert routing.router_for(self.cfg, db, given_router()[0], uid="u1", now=NOW) is None

    def test_an_openrouter_user_gets_their_own_key_only(self) -> None:
        db = world({"connections": {"openrouter": OR_CONN}})
        got = routing.router_for(self.cfg, db, given_router()[0], uid="u1", now=NOW)
        assert got is not None and got.backends == ("openrouter",)

    def test_the_mini_is_unchanged(self) -> None:
        """Not cloud: the same identity function as before."""
        given, _ = given_router()
        db = world(OWNER, "owner-uid")
        assert routing.router_for(SimpleConfig(), db, given, now=NOW) is given
        assert routing.router_for(None, db, given, now=NOW) is given


# ------------------------------------------------------------------------------- audio


class OpenRouterStandIn:
    """What the OpenRouter backend does for one audio part, minus the network."""

    name = "openrouter"
    needs_end = True

    def __init__(self, cost: float = 0.02, ledgered: bool = True) -> None:
        self.asks: list[r.Ask] = []
        self.cost, self.ledgered = cost, ledgered

    def measure(self, ask: r.Ask) -> r.Estimate:
        # The real backend cannot price a part whose end it is not told.
        assert ask.media is not None and (ask.media.end_s is not None or not self.needs_end)
        return r.Estimate(budget_usd=0.02, estimated_cost_usd=0.015, model="m")

    def ask(self, ask: r.Ask) -> r.Answer:
        self.asks.append(ask)
        return r.Answer(
            status=r.STATUS_DONE,
            finished=True,
            answer="hello there",
            segments=[{"start": 0.0, "end": 2.0, "text": "hello there"}],
            answered_by=r.AnsweredBy(tier=r.TIER_PAID, surface="openrouter", channel="api",
                                     model="acme/audio"),
            cost_usd=self.cost,
            cost_complete=True,
            ledgered=self.ledgered,
        )

    def read(self, answer: r.Answer, wait_s: int) -> r.Answer:
        return answer


def audio_rig(tmp_path: Path, backend: OpenRouterStandIn, *, allow_paid: bool = True) -> Any:
    spend: list[Any] = []
    deleted: list[str] = []
    piece = tmp_path / "p.mp3"
    piece.write_bytes(b"x")
    deps = at.Deps(
        gateway=r.Router({"openrouter": backend}, route="openrouter"),  # type: ignore[dict-item]
        upload=lambda path, key: (f"obj/{key}", f"https://storage.example/{key}"),
        delete=deleted.append,
        allow_paid=allow_paid,
        month_allows=lambda cap: (True, ""),
        record_spend=lambda cost, model, index, ledgered=False: spend.append(
            (cost, model, index, ledgered) if ledgered else (cost, model, index)
        ),
        sleep=lambda s: None,
    )
    return deps, piece, spend, deleted


class TestAudioWithNoSeats:
    def test_the_one_ask_is_the_paid_one_with_no_seat_placement(self, tmp_path: Path) -> None:
        backend = OpenRouterStandIn()
        deps, piece, _spend, deleted = audio_rig(tmp_path, backend)
        got = at.ask_part(deps, piece, 0, 0.0, 30.0, video_id="v", attempt="t1-1")
        assert len(backend.asks) == 1
        ask = backend.asks[0]
        assert ask.spend.allow_paid and ask.spend.ceiling_usd == pytest.approx(0.03)
        assert ask.placement is not None and ask.placement.surfaces == ()
        assert got.record["answeredBy"] == "api"
        assert deleted, "the handoff object is still deleted"

    def test_the_part_is_sent_with_its_end_so_openrouter_can_price_it(self, tmp_path: Path) -> None:
        backend = OpenRouterStandIn()
        deps, piece, _spend, _deleted = audio_rig(tmp_path, backend)
        at.ask_part(deps, piece, 0, 0.0, 30.0, video_id="v", attempt="t1-1")
        media = backend.asks[0].media
        assert media is not None and (media.start_s, media.end_s) == (0.0, 30.0)

    def test_a_seats_router_is_sent_the_part_exactly_as_it_always_was(self, tmp_path: Path) -> None:
        """No end on the media: the owner's recorded wire bodies are not to move."""
        backend = OpenRouterStandIn()
        backend.needs_end = False
        deps, piece, _spend, _deleted = audio_rig(tmp_path, backend)
        deps.gateway = r.Router({"bloomwinnow": backend})  # type: ignore[dict-item]
        at.ask_part(deps, piece, 0, 0.0, 30.0, video_id="v", attempt="t1-1")
        media = backend.asks[0].media
        assert media is not None and media.end_s is None

    def test_a_ledgered_cost_is_recorded_as_ledgered_so_the_pot_skips_it(
        self, tmp_path: Path
    ) -> None:
        deps, piece, spend, _ = audio_rig(tmp_path, OpenRouterStandIn(ledgered=True))
        at.ask_part(deps, piece, 0, 0.0, 30.0, video_id="v", attempt="t1-1")
        assert spend == [(0.02, None, 0, True)], "recorded, and marked as ledgered"

    def test_a_cost_nobody_ledgered_still_lands_where_the_seats_path_put_it(
        self, tmp_path: Path
    ) -> None:
        deps, piece, spend, _ = audio_rig(tmp_path, OpenRouterStandIn(ledgered=False))
        at.ask_part(deps, piece, 0, 0.0, 30.0, video_id="v", attempt="t1-1")
        assert [s[0] for s in spend] == [0.02]

    def test_with_the_paid_route_closed_it_fails_in_words_and_asks_nothing(
        self, tmp_path: Path
    ) -> None:
        backend = OpenRouterStandIn()
        deps, piece, _s, deleted = audio_rig(tmp_path, backend, allow_paid=False)
        with pytest.raises(at.PartFailed, match="nothing may transcribe"):
            at.ask_part(deps, piece, 0, 0.0, 30.0, video_id="v", attempt="t1-1")
        assert backend.asks == []
        assert deleted


class TestBuildDepsRouting:
    def test_a_task_with_no_connection_fails_in_words_not_with_a_missing_key(
        self, env: Path
    ) -> None:
        cloud = config.load(env, runner="cloud")
        with pytest.raises(transcript_module.TranscriptUnavailable, match="connection"):
            at.build_deps(cloud, FakeDb(), None, "v", route=lambda given: None)

    def test_the_cloud_builds_no_seat_router_of_its_own(self, env: Path) -> None:
        """Without keys `audio_router` is None, so only the task's own routing can make one."""
        from vid2lang_worker import router_bloomwinnow

        assert router_bloomwinnow.audio_router(config.load(env, runner="cloud"), None) is None


# ----------------------------------------------------------------------- what a person reads


class TestUploadInstead:
    def test_the_words_say_what_to_do(self) -> None:
        assert "upload the video file" in tasks.CLOUD_UPLOAD_INSTEAD

    def test_the_typed_reason_stays_retryable_for_the_caller(self) -> None:
        failure = transcript_module.AudioDownloadFailed("transcription_failed", "403")
        assert failure.reason in transcript_module.TRANSCRIPT_FAILURE_REASONS


# ---------------------------------------------------------------------- credentials in the cloud


class TestCredentialsComeFromThePlatform:
    def test_firestore_in_the_cloud_uses_the_attached_account_without_a_key_file(
        self, env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vid2lang_worker import firestore as fs

        built: list[dict[str, Any]] = []
        monkeypatch.delenv("FIRESTORE_EMULATOR_HOST", raising=False)
        monkeypatch.delenv("PYTEST_VERSION", raising=False)
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        monkeypatch.setattr(fs.firestore, "Client", lambda **kw: built.append(kw) or object())
        fs._cached_client.cache_clear()
        try:
            fs.client(config.load(env, runner="cloud"))
        finally:
            fs._cached_client.cache_clear()
        assert built == [{"project": "your-project-id"}], "no credentials argument: ADC"

    def test_a_mini_without_a_key_still_refuses(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vid2lang_worker import firestore as fs

        monkeypatch.setenv("VID2LANG_SECRETS", str(tmp_path / "none.env"))
        for name in ("GOOGLE_APPLICATION_CREDENTIALS", "VID2LANG_SERVICE_ACCOUNT",
                     "FIRESTORE_EMULATOR_HOST", "VID2LANG_RUNNER"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv("PYTEST_VERSION", raising=False)
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        with pytest.raises(RuntimeError, match="no service-account key"):
            fs.client(config.load(tmp_path))

    def test_storage_in_the_cloud_signs_through_iam_not_a_key(
        self, env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: dict[str, Any] = {}

        class Cloud:
            def __init__(self, credentials_path: str | None = None, adc: bool = False) -> None:
                seen.update(credentials_path=credentials_path, adc=adc)

        monkeypatch.delenv("FIRESTORE_EMULATOR_HOST", raising=False)
        monkeypatch.delenv("VID2LANG_STORAGE", raising=False)
        monkeypatch.setattr(storage, "CloudStorage", Cloud)
        storage.storage_for(config.load(env, runner="cloud"))
        assert seen == {"credentials_path": None, "adc": True}
        seen.clear()
        storage.storage_for(config.load(env))
        assert seen["adc"] is False and seen["credentials_path"]

    def test_signing_asks_iam_with_the_attached_accounts_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import google.auth
        import google.auth.transport.requests as transport

        class Creds:
            service_account_email = "worker@your-project-id.iam.gserviceaccount.com"
            token = None

            def refresh(self, _request: Any) -> None:
                self.token = "short-lived"

        sign: dict[str, Any] = {}

        class Blob:
            def generate_signed_url(self, **kw: Any) -> str:
                sign.update(kw)
                return "https://signed"

        monkeypatch.setattr(google.auth, "default", lambda *a, **k: (Creds(), "vid2lang"))
        monkeypatch.setattr(transport, "Request", lambda: object())
        cloud = storage.CloudStorage.__new__(storage.CloudStorage)
        cloud._adc = True
        cloud._bucket = type("B", (), {"blob": lambda self, _p: Blob()})()
        assert cloud.signed_url("a/b.mp3", hours=1) == "https://signed"
        assert sign["service_account_email"] == Creds.service_account_email
        assert sign["access_token"] == "short-lived"


# ------------------------------------------------------------- the transcript task, end to end


class MergeDb:
    """Just the `videos/{id}` documents a transcript task reads and writes."""

    def __init__(self, video: dict[str, Any] | None = None) -> None:
        self.docs: dict[str, dict[str, Any]] = {"v": dict(video or {"url": "https://y/v"})}

    def collection(self, _name: str) -> MergeDb:
        return self

    def document(self, key: str) -> Any:
        db = self

        class Doc:
            def get(self) -> Any:
                data = db.docs.get(key)
                return type("S", (), {"to_dict": lambda _s: dict(data) if data else None})()

            def set(self, data: dict[str, Any], merge: bool = False) -> None:
                db.docs.setdefault(key, {}).update(data)

        return Doc()


@pytest.fixture
def transcript_task(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`run_transcript_task` with every collaborator replaced, and what was passed recorded."""
    seen: dict[str, Any] = {}

    def transcriber_for(*args: Any, route: Any = None, **kw: Any) -> Any:
        seen["route"] = route
        return lambda *a: None

    monkeypatch.setattr(tasks, "storage_for", lambda _c: object())
    monkeypatch.setattr(tasks, "_user_settings", lambda _db: {"whisperMaxMinutes": 0,
                                                             "reportLanguage": "en"})
    monkeypatch.setattr(tasks.audio_transcript, "transcriber_for", transcriber_for)
    return seen


class TestTheTranscriptTaskInTheCloud:
    def run(self, cfg: Any, monkeypatch: pytest.MonkeyPatch, raises: Exception) -> None:
        def for_video(*_a: Any, **_k: Any) -> Any:
            raise raises

        monkeypatch.setattr(tasks.transcript_module, "for_video", for_video)
        tasks.run_transcript_task(bare_task(runner="cloud"), cfg, MergeDb())

    def test_a_refused_download_tells_the_person_to_upload_the_file(
        self, transcript_task: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        failure = transcript_module.AudioDownloadFailed("transcription_failed", "HTTP 403")
        with pytest.raises(transcript_module.AudioDownloadFailed) as caught:
            self.run(SimpleConfig(cloud=True), monkeypatch, failure)
        assert str(caught.value) == tasks.CLOUD_UPLOAD_INSTEAD
        assert caught.value.reason == "transcription_failed"

    def test_the_mini_keeps_the_message_it_always_had(
        self, transcript_task: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        failure = transcript_module.AudioDownloadFailed("transcription_failed", "HTTP 403")
        with pytest.raises(transcript_module.AudioDownloadFailed) as caught:
            self.run(SimpleConfig(cloud=False), monkeypatch, failure)
        assert str(caught.value) == "HTTP 403"

    def test_the_transcriber_is_given_this_tasks_own_routing(
        self, transcript_task: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked: list[dict[str, Any]] = []

        def router_for(config: Any, db: Any, given: Any, **kw: Any) -> str:
            asked.append({"given": given, **kw})
            return "this user's router"

        monkeypatch.setattr(tasks.routing, "router_for", router_for)
        with pytest.raises(transcript_module.TranscriptUnavailable):
            self.run(SimpleConfig(cloud=True), monkeypatch,
                     transcript_module.TranscriptUnavailable("transcription_failed", "x"))
        route = transcript_task["route"]
        assert route("the seats router") == "this user's router"
        assert asked == [{"given": "the seats router", "uid": "u1", "task_id": "t1",
                          "run_id": None}]


class TestAlignmentRetriesStayWhereTheyBelong:
    def test_a_deferred_alignment_goes_to_the_same_runner_and_user(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        recorder = TestFollowUpsStayWhereTheyBelong.Recorder()
        monkeypatch.setattr(tasks.queue, "TaskQueue", recorder)
        monkeypatch.setattr(tasks, "_record_untimed", lambda *a, **k: None)
        task = bare_task(runner="cloud")
        task.attempts = 1
        tasks._defer_alignment(task, SimpleConfig(cloud=True), None, None, [], "down")
        assert recorder.calls[0]["type"] == "align_captions"
        assert (recorder.calls[0]["runner"], recorder.calls[0]["uid"]) == ("cloud", "u1")


class TestTheDepsOfAnOpenRouterOnlyTask:
    def deps(self, monkeypatch: pytest.MonkeyPatch, env: Path) -> tuple[Any, r.Router]:
        from vid2lang_worker import bloomwinnow_audio as ba
        from vid2lang_worker import budget

        def boom(*_a: Any, **_k: Any) -> Any:
            raise AssertionError("the owner's pot or switch was read for someone else's task")

        monkeypatch.setattr(budget, "verdict", boom)
        monkeypatch.setattr(ba, "transcript_paid_allowed", boom)
        mine = r.Router({"openrouter": OpenRouterStandIn()}, route="openrouter")  # type: ignore[dict-item]
        deps = at.build_deps(
            config.load(env, runner="cloud"), FakeDb(), SimpleConfig(), "v",
            route=lambda given: mine if given is None else None,
        )
        return deps, mine

    def test_it_asks_the_routed_router_and_nothing_of_the_owner(
        self, env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        deps, mine = self.deps(monkeypatch, env)
        assert deps.gateway is mine

    def test_paid_is_allowed_because_the_user_connected_it(
        self, env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        deps, _ = self.deps(monkeypatch, env)
        assert deps.allow_paid is True

    def test_the_month_is_the_users_own_not_the_owners(
        self, env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        deps, _ = self.deps(monkeypatch, env)
        assert deps.month_allows(5.0)[0] is True
