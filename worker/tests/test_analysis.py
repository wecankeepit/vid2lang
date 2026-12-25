from __future__ import annotations

"""What outlived `analysis.py`.

The module this file was named for went on 2026-12-17: its `merge` had one caller, the Twelve
Labs handler, and Gemini's multi-window merge is `mergeStoredParts` in TypeScript. Eleven
tests went with it. These seven did not, because they never tested it -- the monthly cap
agreeing with the TypeScript rule, a budget read that fails holding the run rather than
letting it spend, and the Facebook title and date extraction. They are kept here rather than
moved so the deletion stays one reviewable change; the filename is now the odd part, not the
contents.
"""

def test_worker_and_typescript_agree_on_the_default_caps() -> None:
    import json
    import pathlib
    import re

    from vid2lang_worker.budget import DEFAULT_CAP_USD

    # Two enforcement points, one rule. If these drift, one side silently allows what the
    # other refuses and nobody notices until a bill does.
    source = (
        pathlib.Path(__file__).parents[2] / "packages/shared/src/budget.ts"
    ).read_text()
    block = re.search(r"DEFAULT_MONTHLY_CAP_USD: Record<Engine, number> = \{(.*?)\}", source, re.S)
    assert block, "could not find DEFAULT_MONTHLY_CAP_USD in the shared package"
    shared = dict(re.findall(r"(\w+):\s*([0-9.]+)", block.group(1)))
    assert {k: float(v) for k, v in shared.items()} == DEFAULT_CAP_USD, json.dumps(shared)


def test_budget_verdict_matches_the_shared_rule() -> None:
    from types import SimpleNamespace

    from vid2lang_worker import budget

    # Stand-in Firestore: the owner with a $5 cap, one done run costing $4. `owner: True`
    # and an `id` because the cap no longer comes from the first user document — with four
    # accounts it has to name one, and refuses rather than choosing if it cannot.
    class FakeQuery:
        def __init__(self, docs):
            self._docs = docs

        def where(self, **_):
            return self

        def limit(self, _):
            return self

        def stream(self):
            return iter(self._docs)

    class FakeDb:
        def collection_group(self, _):
            return FakeQuery(
                [
                    SimpleNamespace(
                        to_dict=lambda: {"stage": "done", "usage": {"estimatedCostUsd": 4.0}}
                    )
                ]
            )

        def collection(self, _):
            return FakeQuery(
                [
                    SimpleNamespace(
                        id="owner-uid",
                        to_dict=lambda: {
                            "owner": True,
                            "settings": {"monthlySpendCapUsd": {"twelvelabs": 5.0}},
                        },
                    )
                ]
            )

    db = FakeDb()
    assert budget.verdict(db, "twelvelabs", 0.5).allowed is True
    over = budget.verdict(db, "twelvelabs", 2.0)
    assert over.allowed is False
    assert "monthly cap" in (over.reason or "")
    assert over.spent_usd == 4.0 and over.cap_usd == 5.0


def test_an_unreadable_budget_holds_the_run_and_says_so() -> None:
    from vid2lang_worker import budget

    class ExplodingDb:
        def collection_group(self, _):
            raise RuntimeError("The query requires an index. That index is currently building")

        def collection(self, _):  # pragma: no cover - never reached
            raise AssertionError("should not get this far")

    # Failing closed is the only safe direction for a spend guard: an index still building is
    # not evidence that there is room in the budget.
    decision = budget.verdict(ExplodingDb(), "twelvelabs", 2.0)
    assert decision.allowed is False
    assert decision.unknown is True
    assert "could not read" in (decision.reason or "").lower()
    assert "index is currently building" in (decision.reason or "")
    # The numbers are meaningless when nothing could be read, and must not be presented as
    # though a cap of $0.00 had been configured.
    assert decision.spent_usd == 0.0 and decision.cap_usd == 0.0


class TestFacebookTitles:
    """A platform with no title field still needs one.

    yt-dlp returns the whole post body as the `title` of a Facebook reel. On the first real
    one that was 1,652 characters of bilingual text and hashtags, and it went straight into
    the report's H1, the front matter, and the Reports list row.
    """

    def test_the_first_line_of_the_post_becomes_the_title(self) -> None:
        from vid2lang_worker.gemini_file import title_from

        info = {
            "description": (
                "Day 4 of International Programme on AI Evaluation: Capstone Week! 🚀\n"
                "\n"
                "The fourth day continued at the Universitat Politècnica de València...\n"
                "#ValgrAI #AIEvaluation"
            )
        }
        assert title_from(info) == (
            "Day 4 of International Programme on AI Evaluation: Capstone Week! 🚀"
        )

    def test_a_long_first_line_is_cut_at_a_word(self) -> None:
        from vid2lang_worker.gemini_file import MAX_TITLE, title_from

        title = title_from({"description": "word " * 60})
        assert len(title) <= MAX_TITLE + 1  # the ellipsis
        assert title.endswith("…")
        assert not title.endswith(" …")

    def test_it_falls_back_through_title_then_the_id(self) -> None:
        from vid2lang_worker.gemini_file import title_from

        assert title_from({"title": "A real title"}) == "A real title"
        assert title_from({"id": "123"}) == "Facebook video 123"
        # Whitespace-only description, no title, no id: the trailing space is stripped.
        assert title_from({"description": "   \n  \n"}) == "Facebook video"

    def test_upload_dates_are_normalised_to_iso(self) -> None:
        from vid2lang_worker.gemini_file import upload_date

        # yt-dlp gives YYYYMMDD; every other date in a report is ISO, and a report that
        # mixes the two makes the front matter unparseable by anything reading dates.
        assert upload_date({"upload_date": "20260529"}) == "2026-05-29"
        assert upload_date({"upload_date": ""}) is None
        assert upload_date({}) is None
        assert upload_date({"upload_date": "2026-05-29"}) == "2026-05-29"
