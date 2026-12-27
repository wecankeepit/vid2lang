"""Arm A-prime through bloomwinnow: a local file, uploaded to our bucket and linked.

The difference that matters against the URL path is that **there is no free measurement**.
`measure: true` is not available for a file — the gateway measures it inside the job — so our
own estimate is the only pre-flight number, and the gateway's in-job `over_cap` is the second
gate rather than an independent first one.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from vid2lang_worker import bloomwinnow_video as bv
from vid2lang_worker import gemini_file as gf
from vid2lang_worker.router import RouterError

ANALYSIS = {"sections": [{"heading": "h", "body": "b"}]}


class FakeStorage:
    def __init__(self) -> None:
        self.uploaded: list[tuple[str, str]] = []
        self.deleted: list[str] = []

    def upload_file(self, local_path: Path, storage_path: str, content_type: str) -> str:
        self.uploaded.append((storage_path, content_type))
        return storage_path

    def signed_url(self, storage_path: str, hours: int = 2) -> str:
        self.signed_hours = hours
        return f"https://storage.googleapis.com/bucket/{storage_path}?X-Goog-Signature=abc"

    def delete(self, storage_path: str) -> None:
        self.deleted.append(storage_path)


class FakeGateway:
    def __init__(self, jobs: list[bv.VideoJob]) -> None:
        self.jobs = jobs
        self.asks: list[dict[str, Any]] = []
        self.reads = 0

    def ask(self, **kw: Any) -> bv.VideoJob:
        self.asks.append(kw)
        return self.jobs[0]

    #: **`wait_seconds`, as the real class spells it.**
    #:
    #: This stub said `wait` and so did the call site, so every test here passed while the
    #: real `BloomwinnowVideo.read()` would raise -- which is exactly what a real default
    #: report did in production on 2026-12-16. A stub written to match the caller rather than
    #: the class proves only that the two agree with each other.
    def read(self, video_id: str, wait_seconds: int = 0) -> bv.VideoJob:
        self.reads += 1
        return self.jobs[min(self.reads, len(self.jobs) - 1)]


@pytest.fixture
def media(tmp_path: Path) -> Path:
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"\x00" * 2048)
    return path


class TestWhichFilesThisPathWillTake:
    def test_mp4_and_webm_are_servable(self, tmp_path: Path) -> None:
        for name in ("a.mp4", "a.webm", "a.m4v", "a.mpeg"):
            assert gf.gateway_can_serve(tmp_path / name)[0], name

    def test_an_audio_only_upload_is_not(self, tmp_path: Path) -> None:
        ok, why = gf.gateway_can_serve(tmp_path / "a.mp4", audio_only=True)
        assert not ok
        assert "audio-only" in why

    def test_mov_is_withheld_with_the_reason_rather_than_guessed(self, tmp_path: Path) -> None:
        ok, why = gf.gateway_can_serve(tmp_path / "a.mov")
        assert not ok
        assert "video/quicktime" in why, "the reason must name the spelling conflict"

    def test_mkv_is_not_in_the_contracts_list_at_all(self, tmp_path: Path) -> None:
        ok, why = gf.gateway_can_serve(tmp_path / "a.mkv")
        assert not ok
        assert "not a type the contract names" in why

    def test_no_content_type_is_ever_guessed(self, tmp_path: Path) -> None:
        for name in ("a.mov", "a.mkv", "a.avi", "a"):
            with pytest.raises(gf.GeminiFileError):
                gf.content_type_for(tmp_path / name)


class TestTheUpload:
    def test_the_object_goes_under_the_prefix_the_rules_deny(self, media: Path) -> None:
        storage = FakeStorage()
        path, url, content_type = gf.upload_for_gateway(media, storage, "vid1", "run1")
        assert path == "gateway-media/vid1/run1.mp4"
        assert content_type == "video/mp4"
        assert storage.uploaded == [(path, "video/mp4")]

    def test_the_url_is_a_gcs_host_the_contract_accepts(self, media: Path) -> None:
        _, url, _ = gf.upload_for_gateway(media, FakeStorage(), "vid1", "run1")
        assert url.startswith("https://storage.googleapis.com/")

    def test_the_signature_outlives_a_45_minute_job(self, media: Path) -> None:
        storage = FakeStorage()
        gf.upload_for_gateway(media, storage, "vid1", "run1")
        assert storage.signed_hours >= 1, "the contract's floor"
        assert storage.signed_hours * 3600 > 45 * 60, "a job may run 45 minutes"

    def test_an_empty_file_is_refused_before_it_is_uploaded(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty.mp4"
        empty.write_bytes(b"")
        storage = FakeStorage()
        with pytest.raises(gf.GeminiFileError, match="empty"):
            gf.upload_for_gateway(empty, storage, "v", "r")
        assert storage.uploaded == []

    def test_the_one_gib_ceiling_is_checked_not_the_files_api_two_gb(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        big = tmp_path / "big.mp4"
        big.write_bytes(b"\x00")

        class Stat:
            st_size = gf.MAX_GATEWAY_BYTES + 1

        monkeypatch.setattr(Path, "stat", lambda self: Stat())
        storage = FakeStorage()
        with pytest.raises(gf.GeminiFileError, match="over the 1 GiB"):
            gf.upload_for_gateway(big, storage, "v", "r")
        assert storage.uploaded == []


def arm() -> Any:
    class FakeArm:
        prompt = {"user": "describe it", "system": "SYSTEM"}

        def system_instruction(self) -> str:
            return "SYSTEM WORDS"

    return FakeArm()


def analyze(jobs: list[bv.VideoJob], duration: float = 600.0) -> tuple[Any, FakeGateway]:
    gateway = FakeGateway(jobs)
    out = gf.analyze_via_gateway(
        gateway, arm(), "https://storage.googleapis.com/b/o", "video/mp4", duration, "vid1", "run1"
    )
    return out, gateway


class TestTheAsk:
    def test_the_prompt_and_schema_match_the_other_path(self) -> None:
        _, gateway = analyze(
            [bv.VideoJob(status="done", finished=True, answer=json.dumps(ANALYSIS))]
        )
        ask = gateway.asks[0]
        assert "SYSTEM WORDS" in ask["prompt"] and "describe it" in ask["prompt"]
        assert ask["output_schema"], "the same JSON Schema gates the answer"

    def test_the_object_states_its_type_twice_and_agrees_with_itself(self) -> None:
        _, gateway = analyze(
            [bv.VideoJob(status="done", finished=True, answer=json.dumps(ANALYSIS))]
        )
        video = gateway.asks[0]["video"]
        assert video["mime"] == "video/mp4"
        assert video["resolution"] == "low", "low and medium cost the same; high is 4x"
        assert video["processing"] == "static"

    def test_the_request_id_is_deterministic_so_a_repeat_rejoins(self) -> None:
        first, _ = analyze([bv.VideoJob(status="done", finished=True, answer=json.dumps(ANALYSIS))])
        _, gateway = analyze(
            [bv.VideoJob(status="done", finished=True, answer=json.dumps(ANALYSIS))]
        )
        assert gateway.asks[0]["request_id"] == gf.request_id("file", "vid1", "run1")
        assert first["analysis"] == ANALYSIS

    def test_the_cap_is_twice_our_estimate_and_under_the_ceiling(self) -> None:
        _, gateway = analyze(
            [bv.VideoJob(status="done", finished=True, answer=json.dumps(ANALYSIS))]
        )
        cap = gateway.asks[0]["cap_usd"]
        assert cap == pytest.approx(min(bv.MAX_CAP_USD, max(0.5, gf.estimate_cost_usd(600.0) * 2)))
        assert 0 < cap <= bv.MAX_CAP_USD

    def test_a_very_long_video_still_caps_at_fifteen(self) -> None:
        _, gateway = analyze(
            [bv.VideoJob(status="done", finished=True, answer=json.dumps(ANALYSIS))],
            duration=3 * 3600.0,
        )
        assert gateway.asks[0]["cap_usd"] <= bv.MAX_CAP_USD


class TestWaitingAndMapping:
    def test_an_unfinished_job_is_polled_and_the_create_is_not_repeated(self) -> None:
        jobs = [
            bv.VideoJob(video_id="v1", status="queued", finished=False),
            bv.VideoJob(status="done", finished=True, answer=json.dumps(ANALYSIS)),
        ]
        out, gateway = analyze(jobs)
        assert out["analysis"] == ANALYSIS
        assert len(gateway.asks) == 1, "a paid create is never repeated"
        assert gateway.reads == 1

    def test_a_fenced_answer_is_unwrapped(self) -> None:
        fenced = "```json\n" + json.dumps(ANALYSIS) + "\n```"
        out, _ = analyze([bv.VideoJob(status="done", finished=True, answer=fenced)])
        assert out["analysis"] == ANALYSIS

    def test_a_block_is_a_content_block_so_phase_13_can_see_it(self) -> None:
        for kind in ("prohibited", "recitation"):
            with pytest.raises(gf.GeminiFileError) as caught:
                analyze([bv.VideoJob(status="failed", finished=True, refusal_kind=kind)])
            assert caught.value.kind == "content_blocked"

    def test_a_spend_refusal_is_held_not_failed(self) -> None:
        for reason in bv.HELD_REASONS:
            with pytest.raises(gf.GeminiFileHeld) as caught:
                analyze([bv.VideoJob(status="refused", finished=True, reason=reason)])
            assert caught.value.reason == reason

    def test_another_reason_is_a_failure_not_held_work(self) -> None:
        """Still a failure, and now it says which.

        This asserted `GeminiFileError`, which was the type of the message it should never
        have produced: a `failed` job is finished with no answer, so it fell through to "the
        gateway returned no output" when it had said exactly what went wrong. The type
        changed with that fix; the intent -- a failure, not held work -- is unchanged, and the
        reason is now asserted rather than only the class.
        """
        with pytest.raises(RouterError) as caught:
            analyze([bv.VideoJob(status="failed", finished=True, reason="bad_file")])

        assert caught.value.reason == "bad_file"
        assert "no output" not in str(caught.value)

    def test_no_answer_is_an_invalid_output(self) -> None:
        with pytest.raises(gf.GeminiFileError) as caught:
            analyze([bv.VideoJob(status="done", finished=True, answer=None)])
        assert caught.value.kind == "invalid_output"

    def test_tool_use_folds_into_input_and_thinking_into_output(self) -> None:
        out, _ = analyze(
            [
                bv.VideoJob(
                    status="done",
                    finished=True,
                    answer=json.dumps(ANALYSIS),
                    usage={
                        "inputTokens": 100,
                        "toolUseTokens": 900,
                        "outputTokens": 10,
                        "thoughtTokens": 40,
                    },
                )
            ]
        )
        assert out["input_tokens"] == 1000
        assert out["output_tokens"] == 50

    def test_the_ratio_is_billed_over_our_estimate(self) -> None:
        out, _ = analyze(
            [bv.VideoJob(status="done", finished=True, answer=json.dumps(ANALYSIS), cost_usd=0.50)]
        )
        assert out["ratio"] == pytest.approx(0.50 / gf.estimate_cost_usd(600.0))

    def test_no_cost_line_gives_no_ratio_rather_than_a_zero(self) -> None:
        out, _ = analyze([bv.VideoJob(status="done", finished=True, answer=json.dumps(ANALYSIS))])
        assert out["ratio"] is None, "a zero here would read as a free run"


class TestLinkUnreadable:
    """§15.20 (bloomwinnow 5e31189), added for "vid2lang's links that expired mid-batch"."""

    def test_a_transient_link_failure_says_so_instead_of_reporting_silence(self) -> None:
        """A 5xx or a dead socket arrives as `failed` with `retryable: true`.

        The contract's own wording for this row is "the link answered 503: the storage service
        had trouble; ask again" -- which the caller never saw, because a failed job was
        reported as no output at all.
        """
        with pytest.raises(RouterError) as caught:
            analyze(
                [
                    bv.VideoJob(
                        status="failed",
                        finished=True,
                        reason="link_unreadable",
                        retryable=True,
                        error="the link answered 503: the storage service had trouble",
                    )
                ]
            )

        assert caught.value.reason == "link_unreadable"
        assert "retryable=true" in str(caught.value)
        assert "503" in str(caught.value)

    def test_a_dead_link_is_refused_and_carries_its_reason(self) -> None:
        """A 401/403/404/410 arrives as `refused` with `retryable: false`."""
        with pytest.raises(RouterError) as caught:
            analyze(
                [
                    bv.VideoJob(
                        status="refused",
                        finished=True,
                        reason="link_unreadable",
                        retryable=False,
                        error="the link answered 403: it may have expired; sign a fresh one",
                    )
                ]
            )

        assert caught.value.reason == "link_unreadable"

    def test_it_does_not_buy_the_direct_path(self) -> None:
        """The control, and the one that protects money.

        `link_unreadable` must not read as plumbing: the gateway deliberately offers no
        `paidOption` for it, and a run that treated it as one would pay Google directly for
        every expired link. Only `no_key` and `key_unusable` are plumbing.
        """
        error = bv.BloomwinnowVideoError("...", reason="link_unreadable")

        assert bv.gateway_fallback_reason(error) is None
        assert bv.plumbing_reason("link_unreadable") is None
