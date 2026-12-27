"""The YouTube-link fallback for eyes on a worker with no seats (and its parts).

The link route is only ever a fallback for a failed download; see `eyes_range._run_request`.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from vid2lang_worker import eyes_range as er
from vid2lang_worker import router as r
from vid2lang_worker.render import load_prompts

PROMPTS = load_prompts()


class TestThePrompt:
    def test_a_clip_prompt_is_what_it_always_was(self) -> None:
        text = er.build_prompt(PROMPTS, 30.0, [], no_transcript=True)
        assert "Describe seconds 0 to 30 of this video" in text
        assert "measured from the start of that span" in text
        assert "Shots run in order from 0 to 30" in text

    def test_a_link_prompt_asks_for_absolute_times_over_the_window(self) -> None:
        text = er.build_prompt(
            PROMPTS, 100.0, [], no_transcript=True, start=70.0, absolute_times=True
        )
        assert "Describe seconds 70 to 100 of this video" in text
        assert "from the start of the whole video (absolute)" in text
        assert "measured from the start of that span" not in text
        assert "Shots run in order from 70 to 100" in text
        assert "{" not in text.split("MOVERS")[0], "no placeholder is left in the span part"

    def test_a_reworded_prompt_is_an_error_not_a_contradiction(self) -> None:
        user = PROMPTS["eyesV1User"].replace("Every time", "Each time")
        reworded = {**PROMPTS, "eyesV1User": user}
        with pytest.raises(er.RangeFailure, match="no longer says"):
            er.build_prompt(reworded, 100.0, [], True, start=70.0, absolute_times=True)


class TestTheModelClaim:
    def job(self, surface: str | None, model: str | None) -> Any:
        return SimpleNamespace(
            answered_by=r.AnsweredBy(surface=surface), model=model, route="bloomwinnow-api",
            seat=None,
        )

    def test_openrouter_names_the_model_that_answered_not_the_one_eyes_defaults_to(self) -> None:
        claim = er.window_claim(self.job("openrouter", "google/gemini-3.5-flash"))
        assert claim == {"model": "google/gemini-3.5-flash", "modelSurface": "openrouter",
                         "modelIsDefault": False}

    def test_the_paid_gateway_keeps_its_old_claim(self) -> None:
        claim = er.window_claim(self.job("api", "whatever"))
        assert claim["model"] == er.MODEL and claim["modelSurface"] is None


# ---------------------------------------------------------------------------- the whole route

from test_eyes_range import (  # noqa: E402
    FakeDb,
    Harness,
    overview_answer,
    overview_db,
    plumbing,  # noqa: F401 - the autouse fixture the fake Firestore needs
    range_answer,
    request,
)


class LinkBackend:
    """OpenRouter as the eyes path sees it: one paid answer per ask, priced by the link."""

    name = "openrouter"

    def __init__(self, answers: list[str] | None = None, estimate: float = 0.5,
                 declined: str | None = None, decline_after: int = 0) -> None:
        self.decline_after = decline_after
        self.asks: list[r.Ask] = []
        self.answers = list(answers or [])
        self.estimate = estimate
        self.declined = declined

    def measure(self, ask: r.Ask) -> r.Estimate:
        assert ask.media is not None and ask.media.duration_s, "priced for the whole video"
        return r.Estimate(budget_usd=self.estimate, estimated_cost_usd=self.estimate,
                          model="google/gemini-3.5-flash")

    def ask(self, ask: r.Ask) -> r.Answer:
        self.asks.append(ask)
        if self.declined and len(self.asks) > self.decline_after:
            return r.Answer(status=r.STATUS_FAILED, finished=True, reason=self.declined,
                            declined=True, error=self.declined)
        return r.Answer(
            status=r.STATUS_DONE, finished=True, answer=self.answers.pop(0),
            answered_by=r.AnsweredBy(tier=r.TIER_PAID, surface="openrouter", channel="api",
                                     model="google/gemini-3.5-flash"),
            model="google/gemini-3.5-flash", cost_usd=0.2, cost_complete=True, ledgered=True,
            way="file", free=False,
        )

    def read(self, answer: r.Answer, wait_s: int) -> r.Answer:
        return answer


def refused_fetch(reason: str = "fetch_failed") -> Any:
    def fetch(_p: Any, _w: Any) -> Any:
        raise er.RangeFailure(reason, "yt-dlp: HTTP Error 403")

    return fetch


def rig(backend: Any, db: Any, *, fetch: Any = None, seats: bool = False) -> Harness:
    backends: dict[str, Any] = {"openrouter": backend}
    if seats:
        backends["bloomwinnow"] = backend
    gateway = r.Router(backends, route="bloomwinnow" if seats else "openrouter")
    h = Harness(db, SimpleNamespace(), None)  # type: ignore[arg-type]
    h.deps.gateway = gateway
    h.deps.prompts = PROMPTS
    h.deps.fetch_source = fetch or refused_fetch()
    h.seats_on = False
    return h


def failure_of(h: Harness) -> dict[str, Any]:
    assert h.db.doc["status"] == "failed"
    return h.db.doc["failure"]


def paid_request(**over: Any) -> dict[str, Any]:
    return request(**{"allowPaid": True, "maxCostUsd": 5.0, **over})


class TestTheRangeThroughALink:
    def test_a_failed_download_is_asked_through_the_link_and_says_so(self) -> None:
        backend = LinkBackend([range_answer(25.0)])
        h = rig(backend, FakeDb(paid_request()))
        h.run()
        doc = h.db.doc
        assert doc["status"] == "done", doc.get("failure")
        [window] = doc["windows"]
        made = window["madeFrom"]
        assert made["way"] == "link" and made["clip"] == {"startSeconds": 0.0, "offsetExact": False}
        assert made["model"] == "google/gemini-3.5-flash" and made["modelSurface"] == "openrouter"
        [ask] = backend.asks
        assert ask.media is not None
        assert ask.media.url == "https://www.youtube.com/watch?v=vid11111111"
        assert (ask.media.start_s, ask.media.end_s, ask.media.duration_s) == (5.0, 25.0, 40.0)
        assert ask.spend.allow_paid and ask.spend.ceiling_usd is not None
        assert "Describe seconds 5 to 25 of this video" in ask.prompt
        assert "whole video (absolute)" in ask.prompt
        assert ask.need.time is not None and ask.need.level == r.LEVEL_BEST

    def test_every_time_is_inside_the_window_and_no_precision_is_claimed(self) -> None:
        h = rig(LinkBackend([range_answer(25.0)]), FakeDb(paid_request()))
        h.run()
        shots = h.db.doc["result"]["shots"]
        assert shots and all(s["start"] >= 5.0 and s["end"] <= 25.0 for s in shots)
        events = h.db.doc["result"]["events"]
        assert [e["start"] for e in events] == [13.5], "read as the video's own seconds"
        assert events and all(e["time"]["precisionSeconds"] is None for e in events)

    def test_no_sound_is_asked_and_the_result_says_so(self) -> None:
        backend = LinkBackend([range_answer(25.0)])
        h = rig(backend, FakeDb(paid_request()))
        h.run()
        assert len(backend.asks) == 1
        assert "sound" in h.db.doc["partial"]["missing"]

    def test_the_bill_is_accounted_as_the_users_ledger_not_the_pot(self) -> None:
        h = rig(LinkBackend([range_answer(25.0)]), FakeDb(paid_request()))
        h.run()
        assert h.db.doc["windows"][0]["costUsd"] == pytest.approx(0.2)
        [attempt] = h.db.docs["eyesSpend"].values()
        assert attempt["paidUsd"] == pytest.approx(0.2)
        assert attempt["ledgeredUsd"] == pytest.approx(0.2)

    def test_a_price_over_the_requests_limit_is_refused_in_words_before_asking(self) -> None:
        backend = LinkBackend(estimate=2.0)
        h = rig(backend, FakeDb(paid_request(maxCostUsd=1.0)))
        h.run()
        fail = failure_of(h)
        assert fail["reason"] == "spend_held"
        assert "$2.00" in fail["message"] and "$1.00" in fail["message"]
        assert "whole" in fail["message"] and "Upload the file" in fail["message"]
        assert backend.asks == []

    def test_every_piece_is_billed_for_the_whole_video_so_the_total_is_checked(self) -> None:
        """Two 30 s pieces at $0.6 each are $1.20, over a $1.00 limit, though one fits."""
        backend = LinkBackend(estimate=0.6)
        db = FakeDb(paid_request(start=0.0, end=60.0, maxCostUsd=1.0, durationSeconds=120.0))
        h = rig(backend, db)
        h.run()
        fail = failure_of(h)
        assert fail["reason"] == "spend_held" and "$1.20" in fail["message"]
        assert backend.asks == []

    def test_a_range_of_too_many_pieces_says_to_upload_instead(self) -> None:
        backend = LinkBackend()
        db = FakeDb(paid_request(start=0.0, end=3000.0, durationSeconds=3600.0, maxCostUsd=None))
        h = rig(backend, db)
        h.run()
        fail = failure_of(h)
        assert fail["reason"] == "fetch_failed" and "Upload the file" in fail["message"]
        assert backend.asks == []

    def test_a_request_with_no_length_cannot_be_priced_so_it_is_not_asked(self) -> None:
        backend = LinkBackend()
        h = rig(backend, FakeDb(paid_request(durationSeconds=None)))
        h.run()
        fail = failure_of(h)
        assert fail["reason"] == "fetch_failed" and "length" in fail["message"]
        assert backend.asks == []

    def test_a_range_past_the_end_is_still_that(self) -> None:
        h = rig(LinkBackend(), FakeDb(paid_request(start=30.0, end=80.0)))
        h.run()
        assert failure_of(h)["reason"] == "range_beyond_video"

    def test_a_backend_that_declines_is_a_held_spend_in_its_own_words(self) -> None:
        h = rig(LinkBackend(declined="month_cap"), FakeDb(paid_request()))
        h.run()
        fail = failure_of(h)
        assert fail["reason"] == "spend_held" and "month_cap" in fail["message"]


    def test_a_decline_after_a_piece_was_answered_keeps_it_and_stops_in_words(self) -> None:
        backend = LinkBackend([range_answer(30.0)], declined="month_cap", decline_after=1)
        db = FakeDb(paid_request(start=0.0, end=60.0, durationSeconds=120.0))
        h = rig(backend, db)
        h.run()
        fail = failure_of(h)
        assert fail["reason"] == "spend_held" and "month_cap" in fail["message"]
        assert len(backend.asks) == 2


class TestWhenTheLinkIsNotAllowed:
    """The fetch failure stays what it was: the link is a fallback and nothing else."""

    def check(self, h: Harness, backend: LinkBackend, reason: str = "fetch_failed") -> None:
        h.run()
        assert failure_of(h)["reason"] == reason
        assert "403" in failure_of(h)["message"], "the original failure, untouched"
        assert backend.asks == []

    def test_with_the_paid_route_not_allowed(self) -> None:
        backend = LinkBackend([range_answer(25.0)])
        self.check(rig(backend, FakeDb(request(allowPaid=False))), backend)

    def test_for_an_upload_there_is_no_link(self) -> None:
        backend = LinkBackend([range_answer(25.0)])
        db = FakeDb(paid_request(source={"kind": "upload", "videoId": "x", "storagePath": "p"}))
        self.check(rig(backend, db), backend)

    def test_for_a_failure_that_is_not_a_failed_download(self) -> None:
        backend = LinkBackend([range_answer(25.0)])
        h = rig(backend, FakeDb(paid_request()), fetch=refused_fetch("video_unavailable"))
        self.check(h, backend, "video_unavailable")

    def test_with_a_seat_in_the_router_the_seats_path_is_unchanged(self) -> None:
        backend = LinkBackend([range_answer(25.0)])
        self.check(rig(backend, FakeDb(paid_request()), seats=True), backend)


class TestTheOverviewThroughALink:
    def test_one_whole_video_ask_with_no_sound_and_a_link_window(self) -> None:
        backend = LinkBackend([overview_answer(40.0)])
        db = overview_db(allowPaid=True, maxCostUsd=5.0)
        h = rig(backend, db)
        h.run(overview=True)
        assert h.db.doc["status"] == "done", h.db.doc.get("failure")
        [window] = h.db.doc["windows"]
        assert window["madeFrom"]["way"] == "link"
        [ask] = backend.asks
        assert ask.media is not None and ask.media.duration_s == 40.0
        assert (ask.media.start_s, ask.media.end_s) == (0.0, 40.0)

    def test_a_price_over_the_limit_is_refused_before_asking(self) -> None:
        backend = LinkBackend(estimate=3.0)
        h = rig(backend, overview_db(allowPaid=True, maxCostUsd=1.0))
        h.run(overview=True)
        assert failure_of(h)["reason"] == "spend_held" and backend.asks == []
