"""A task whose user has no way to be answered is told so before anything is downloaded.

The cloud worker's first test task had a user with no OpenRouter connection, and the failure
that came back was a yt-dlp 403: minutes of egress, then the wrong reason. Three places now
decide first: `router_for` (a connection with no key stored is not one), `eyes_range.run`
(no gateway means no fetch), and the transcriber's `ready()` (asked before the audio is fetched).
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_eyes_range import (  # noqa: F401 - plumbing is the autouse fixture the fake needs
    FakeDb,
    Harness,
    plumbing,
    request,
)
from test_routing import BLOOM_CONN, OR_CONN, OWNER, given_router, world

from vid2lang_worker import audio_transcript as at
from vid2lang_worker import eyes_range as er
from vid2lang_worker import routing
from vid2lang_worker import transcript as tr
from vid2lang_worker.connection_keys import key_is_stored

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
CLOUD = SimpleNamespace(cloud=True)


class TestAConnectionNeedsItsKey:
    def test_a_user_who_connected_on_paper_has_no_router(self) -> None:
        db = world({"connections": {"openrouter": OR_CONN}}, key=False)
        assert routing.router_for(CLOUD, db, None, uid="u1", now=NOW) is None

    def test_the_same_user_with_a_key_stored_has_one(self) -> None:
        db = world({"connections": {"openrouter": OR_CONN}})
        got = routing.router_for(CLOUD, db, None, uid="u1", now=NOW)
        assert got is not None and got.backends == ("openrouter",)

    def test_the_owner_with_a_connection_and_no_key_keeps_their_seats_only(self) -> None:
        given, _ = given_router()
        db = world({**OWNER, "connections": {"openrouter": OR_CONN}}, "owner-uid", key=False)
        got = routing.router_for(SimpleNamespace(), db, given, uid="owner-uid", now=NOW)
        assert got is not None and got.backends == ("bloomwinnow",)

    def test_a_bucket_iii_user_without_a_cloud_seat_and_no_key_has_nothing(self) -> None:
        db = world({"connections": {"openrouter": OR_CONN, "bloomwinnow": BLOOM_CONN}}, key=False)
        assert routing.router_for(CLOUD, db, None, uid="u1", now=NOW) is None

    def test_a_read_that_fails_is_not_taken_for_no_key(self) -> None:
        class Broken:
            def document(self, _p: str) -> Any:
                raise RuntimeError("blip")

        assert key_is_stored(Broken(), "u1") is True


class TestEyesFetchesNothingWithoutAGateway:
    @pytest.mark.parametrize("overview", [False, True])
    def test_it_fails_in_words_and_never_downloads(self, overview: bool) -> None:
        db = FakeDb(request(mode="overview" if overview else "range", allowPaid=True))

        def fetch(_p: Any, _w: Any) -> Any:
            raise AssertionError("nothing may be downloaded")

        h = Harness(db, SimpleNamespace(), None)  # type: ignore[arg-type]
        h.deps.gateway = None
        h.deps.fetch_source = fetch
        er.run(db, {"eyesId": "eyes_abc", "attempt": 1}, h.deps, overview=overview)
        assert db.doc["status"] == "failed"
        failure = db.doc["failure"]
        assert failure["reason"] == "seats_unavailable"
        assert "connect OpenRouter first" in failure["message"]
        assert "Nothing was downloaded" in failure["message"]


class TestTheTranscriberSaysSoBeforeTheAudio:
    def transcriber(self, monkeypatch: pytest.MonkeyPatch) -> Any:
        from vid2lang_worker import router_bloomwinnow

        monkeypatch.setattr(router_bloomwinnow, "audio_router", lambda *_a: None)
        return at.transcriber_for(
            CLOUD, SimpleNamespace(), SimpleNamespace(), "v", 1, route=lambda _g: None
        )

    def test_ready_raises_the_failure_in_words(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with pytest.raises(tr.TranscriptUnavailable) as caught:
            self.transcriber(monkeypatch).ready()
        assert "connect OpenRouter first" in str(caught.value)

    def test_the_audio_is_never_downloaded_for_a_task_with_no_connection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        auto = tr.Transcript(source="youtube_auto", segments=[])
        tracks = SimpleNamespace(manual=None, auto=auto, duration_seconds=100,
                                 detected_language="en", declared_language=None, heatmap=None)
        monkeypatch.setattr(tr, "fetch_tracks", lambda *a, **k: tracks)

        def download(*_a: Any, **_k: Any) -> Path:
            raise AssertionError("the audio was fetched")

        monkeypatch.setattr(tr, "download_audio", download)
        with pytest.raises(tr.TranscriptUnavailable) as caught:
            tr.for_video("v", transcriber=self.transcriber(monkeypatch))
        assert not isinstance(caught.value, tr.AudioDownloadFailed)
        assert caught.value.reason == "transcription_failed"

    def test_a_transcriber_with_no_preflight_is_asked_as_it_always_was(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        auto = tr.Transcript(source="youtube_auto", segments=[])
        tracks = SimpleNamespace(manual=None, auto=auto, duration_seconds=100,
                                 detected_language="en", declared_language=None, heatmap=None)
        monkeypatch.setattr(tr, "fetch_tracks", lambda *a, **k: tracks)
        monkeypatch.setattr(tr, "download_audio", lambda *a, **k: Path("a.mp3"))
        got = tr.for_video("v", transcriber=lambda *_a: tr.Transcript(source="x", segments=[]))
        assert got.source == "x"

    def test_the_collaborators_are_built_once_for_the_task(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from vid2lang_worker import media

        built: list[int] = []
        monkeypatch.setattr(at, "build_deps", lambda *a, **k: built.append(1) or object())
        monkeypatch.setattr(media, "probe", lambda _p: {"durationSeconds": 5.0})
        monkeypatch.setattr(at, "transcribe", lambda *_a, **_k: "T")
        run = at.transcriber_for(None, None, None, "v", 1)
        assert built == []
        run.ready()  # type: ignore[attr-defined]
        assert run(tmp_path / "a.mp3", None, None) == "T"
        assert built == [1]


class TestAnUploadIsNotFetchedEither:
    def test_the_transcript_task_asks_ready_before_pulling_the_file(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from test_cloud_worker import bare_task

        from vid2lang_worker import tasks

        def transcriber(*_a: Any) -> Any:
            raise AssertionError("never reached")

        def ready() -> None:
            raise tr.TranscriptUnavailable("transcription_failed", "connect OpenRouter first")

        transcriber.ready = ready  # type: ignore[attr-defined]

        def fetch(*_a: Any, **_k: Any) -> Any:
            raise AssertionError("the upload was pulled")

        monkeypatch.setattr(at, "transcriber_for", lambda *_a, **_k: transcriber)
        monkeypatch.setattr(tasks.routing, "is_owners_task", lambda *_a: False)
        monkeypatch.setattr(tasks, "_user_settings", lambda _db: {})
        monkeypatch.setattr(tasks, "storage_for", lambda _c: None)
        monkeypatch.setattr(tasks.media_module, "source_for",
                            lambda *_a: SimpleNamespace(is_upload=True))
        monkeypatch.setattr(tasks.media_module, "fetch", fetch)
        doc = SimpleNamespace(
            set=lambda *_a, **_k: None, get=lambda: SimpleNamespace(to_dict=lambda: {})
        )
        db = SimpleNamespace(collection=lambda _n: SimpleNamespace(document=lambda _i: doc))
        with pytest.raises(tr.TranscriptUnavailable, match="connect OpenRouter first"):
            tasks.run_transcript_task(bare_task(runner="cloud"), SimpleNamespace(), db)  # type: ignore[arg-type]
