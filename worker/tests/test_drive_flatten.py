"""The naming rule, and the cases in the real archive that made it what it is."""

from __future__ import annotations

from vid2lang_worker.drive_flatten import (
    MAX_NAME,
    Report,
    author,
    file_name,
    plan,
    year,
)


def _report(**kwargs) -> Report:
    base = dict(
        doc_id="d",
        video_id="v",
        engine="gemini",
        channel="Marques Brownlee",
        title="iPhone 18 Pro/Duo Impressions: Mogged",
        published_at="2026-09-01",
        drive_file_id="f",
    )
    base.update(kwargs)
    return Report(**base)


class TestName:
    def test_the_worked_example(self):
        named = file_name(
            "Marques Brownlee", "iPhone 18 Pro/Duo Impressions: Mogged", "2026-09-01"
        )
        assert named is not None
        assert named.name == "Marques Brownlee 2026 iphone 18 pro duo impressions mogged.pdf"

    def test_punctuation_becomes_a_space_rather_than_nothing(self):
        # `Pro/Duo` run together would be `prodduo`, which is a different word.
        assert "pro duo" in file_name("A", "Pro/Duo", "2026-01-01").name

    def test_emoji_go_the_same_way_as_punctuation(self):
        named = file_name("valgrAI", "Day 1 of Capstone Week in Valencia! 🚀", "2026-05-26")
        assert named.name == "valgrAI 2026 day 1 of capstone week in valencia.pdf"


class TestAuthor:
    def test_an_unstyled_name_is_lifted(self):
        assert author("marques brownlee") == "Marques Brownlee"

    def test_a_styled_name_is_left_alone(self):
        # `.title()` would give `Valgrai`, `Betnetworks`, `Deeplearningai` — the capitals are
        # the author's own and mean something.
        assert author("valgrAI") == "valgrAI"
        assert author("BETNetworks") == "BETNetworks"
        assert author("DeepLearningAI") == "DeepLearningAI"

    def test_lookalike_punctuation_is_folded_before_it_is_stripped(self):
        # `t3․gg` uses U+2024 ONE DOT LEADER, not a full stop; without NFKC it survives the
        # alnum filter and lands in a filename as a character nobody can type.
        #
        # `T3 Gg` and not `T3gg` is the cost of one rule rather than two: the same
        # punctuation-becomes-a-space rule that keeps `Pro/Duo` from reading `prodduo` also
        # splits a domain. Splitting a domain is ugly; running two words together changes
        # what they say, so the rule is kept and this is what it does to one channel name.
        assert author("Theo - t3․gg") == "Theo T3 Gg"

    def test_curly_quotes_and_em_dashes_go(self):
        assert author("Cherry “RevCherry” Dunagan") == "Cherry RevCherry Dunagan"
        assert author("8 News Now — Las Vegas") == "8 News Now Las Vegas"


class TestYear:
    def test_all_three_formats_in_the_archive(self):
        assert year("20260326") == "2026"  # yt-dlp writes YYYYMMDD
        assert year("2026-05-26") == "2026"
        assert year("2026-05-18T14:45:42Z") == "2026"  # the Data API's publishedAt
        assert year("2026-05-18 14:45:42+00:00") == "2026"

    def test_the_first_youtube_video_is_inside_the_plausible_range(self):
        # `Me at the zoo`, 2005-04-24. The lower bound is not decorative — it is one month
        # below a real row in this archive.
        assert year("2005-04-24T03:31:52Z") == "2005"

    def test_an_unknown_format_is_not_guessed_at(self):
        # The first four characters of something unrecognised are not a year, and returning
        # them would be indistinguishable from having read a date correctly.
        assert year("26/05/2026") is None
        assert year("May 2026") is None
        assert year("") is None
        assert year(None) is None

    def test_a_number_that_is_not_a_plausible_year_is_refused(self):
        assert year("19990101") is None
        assert year("99999999") is None


class TestTruncation:
    def test_a_long_title_is_cut_at_a_word_boundary_and_says_so(self):
        named = file_name("Author", "word " * 60, "2026-01-01")
        assert named.truncated
        assert len(named.name) <= MAX_NAME + len(".pdf")
        assert not named.name.removesuffix(".pdf").endswith(" ")

    def test_a_short_title_is_not_marked_truncated(self):
        assert not file_name("Author", "short", "2026-01-01").truncated

    def test_the_longest_real_name_in_the_archive_survives_whole(self):
        # The case that moved the cap from 120 to 160: the forty-seven-character channel and
        # the longest title filed under it. At 120 this lost its last three words; the words
        # were the ones saying which session it was. Measured rather than judged — the whole
        # archive was modelled at 120, 160 and 200, and 160 is where truncation goes to zero.
        named = file_name(
            "AI Evaluation Programme: Capabilities and Safety",
            "Session 3: Evaluating Dangerous Capabilities in Frontier Models, "
            "and What We Learned From Getting It Wrong",
            "2026-03-26",
        )
        assert not named.truncated
        assert named.name.endswith("from getting it wrong.pdf")
        assert len(named.name) <= MAX_NAME + len(".pdf")


class TestSmallWords:
    def test_a_joining_word_stays_down_when_it_is_not_first(self):
        assert author("AI Evaluation Programme: Capabilities and Safety") == (
            "AI Evaluation Programme Capabilities and Safety"
        )

    def test_a_joining_word_leading_the_name_is_still_lifted(self):
        # `the daily` is a channel called The Daily, not one called `the Daily`.
        assert author("the daily") == "The Daily"

    def test_an_author_who_capitalised_it_keeps_it(self):
        # Checked after the styled rule, not before: a capital the author typed is a fact
        # about their name, and this rule is only allowed to correct our own guess.
        assert author("Rock And Roll Radio") == "Rock And Roll Radio"

    def test_a_short_word_that_is_not_a_joining_word_is_lifted(self):
        # A length rule would have lowered `vs` and `ai` alike. This is a closed list.
        assert author("ai odyssey") == "Ai Odyssey"


class TestPlan:
    def test_one_file_per_video_and_the_loser_is_a_removal(self):
        result = plan([
            _report(doc_id="a", engine="gemini", drive_file_id="fa"),
            _report(doc_id="b", engine="twelvelabs", drive_file_id="fb"),
        ])
        assert [r.doc_id for r in result.renames] == ["a"]
        assert [r.doc_id for r in result.removals] == ["b"]
        assert "twelvelabs is the second copy" in result.removals[0].reason

    def test_free_loses_to_both(self):
        result = plan([
            _report(doc_id="f", engine="free", drive_file_id="ff"),
            _report(doc_id="t", engine="twelvelabs", drive_file_id="ft"),
        ])
        assert [r.doc_id for r in result.renames] == ["t"]

    def test_a_second_copy_that_was_never_in_drive_is_not_a_removal(self):
        # Queueing a trash request with no file id would either do nothing or, worse, be
        # completed against whatever id a later reader invented.
        result = plan([
            _report(doc_id="a", engine="gemini", drive_file_id="fa"),
            _report(doc_id="b", engine="twelvelabs", drive_file_id=None),
        ])
        assert result.removals == []
        assert "never in Drive" in result.skipped[0].reason

    def test_a_video_with_no_publication_date_is_skipped_not_renamed(self):
        result = plan([_report(published_at=None)])
        assert result.renames == []
        assert "publication date is missing" in result.skipped[0].reason

    def test_a_report_never_copied_to_drive_is_skipped_with_the_name_it_will_get(self):
        result = plan([_report(drive_file_id=None)])
        assert result.renames == []
        assert "iphone 18 pro duo impressions mogged.pdf" in result.skipped[0].reason

    def test_two_videos_wanting_one_name_both_take_the_longer_form(self):
        # Not one of them. Awarding the short name to whichever came first would make it
        # depend on iteration order, and would leave a file whose name says it is the only
        # report of that title. The same rule the mirror settled on, for the same reason.
        result = plan([
            _report(doc_id="a", video_id="v1", drive_file_id="fa"),
            _report(doc_id="b", video_id="v2", drive_file_id="fb"),
        ])
        assert sorted(r.new_name for r in result.renames) == [
            "Marques Brownlee 2026 iphone 18 pro duo impressions mogged.v1.pdf",
            "Marques Brownlee 2026 iphone 18 pro duo impressions mogged.v2.pdf",
        ]
        assert set(next(iter(result.contested.values()))) == {"v1", "v2"}
        assert result.runnable

    def test_an_uncontested_name_is_not_qualified(self):
        assert plan([_report()]).renames[0].new_name.endswith("mogged.pdf")

    def test_runnable_is_a_real_check_on_the_final_names(self):
        # It should always be true now, which is why it is worth asserting: what makes it
        # true is the disambiguator, and two files quietly renamed to one name would be
        # found by a person looking at their folder rather than by us.
        assert plan([_report()]).runnable


class TestExplicitRemoval:
    def test_a_named_video_loses_every_copy_and_is_not_renamed(self):
        result = plan(
            [
                _report(doc_id="a", video_id="up_e2e_video01", engine="gemini",
                        drive_file_id="fa"),
                _report(doc_id="b", video_id="up_e2e_video01", engine="twelvelabs",
                        drive_file_id="fb"),
            ],
            remove={"up_e2e_video01": "deploy-check litter"},
        )
        assert result.renames == []
        assert [r.doc_id for r in result.removals] == ["a", "b"]
        assert all(r.reason == "deploy-check litter" for r in result.removals)

    def test_a_video_not_named_is_untouched_by_the_list(self):
        result = plan([_report()], remove={"somebody_else": "litter"})
        assert [r.doc_id for r in result.renames] == ["d"]
        assert result.removals == []

    def test_a_named_video_with_no_drive_copy_is_reported_not_invented(self):
        # A trash request with no file id is either a no-op or, if something later fills the
        # gap, a request against an id nobody chose.
        result = plan([_report(drive_file_id=None)], remove={"v": "litter"})
        assert result.removals == []
        assert "never in Drive" in result.skipped[0].reason
