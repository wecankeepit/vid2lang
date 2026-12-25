"""The eyes task's inputs, where a missing field is not a missing capability.

The first real agentic job failed on a YouTube video with "needs a public video URL", because
`VideoDoc.url` is written only where the URL cannot be derived from the id. These pin that
down so the next person does not rediscover it with someone else's money.
"""

from __future__ import annotations

from vid2lang_worker import eyes


def test_youtube_url_is_derived_from_the_id() -> None:
    uri, platform = eyes.video_uri({}, "zYhyHqLlktg")
    assert platform == "youtube"
    assert uri == "https://www.youtube.com/watch?v=zYhyHqLlktg"


def test_an_absent_platform_is_youtube() -> None:
    # Everything written before Facebook support has no platform at all.
    uri, _ = eyes.video_uri({"platform": None}, "abc12345678")
    assert uri == "https://www.youtube.com/watch?v=abc12345678"


def test_a_stored_url_wins() -> None:
    uri, platform = eyes.video_uri(
        {"platform": "facebook", "url": "https://www.facebook.com/watch/?v=1"}, "ignored"
    )
    assert platform == "facebook"
    assert uri == "https://www.facebook.com/watch/?v=1"


def test_a_facebook_video_without_a_url_has_none() -> None:
    uri, platform = eyes.video_uri({"platform": "facebook"}, "ignored")
    assert platform == "facebook"
    assert uri is None


def test_an_upload_has_no_uri() -> None:
    uri, platform = eyes.video_uri({"platform": "upload"}, "ignored")
    assert platform == "upload"
    assert uri is None


def test_windows_cover_the_video_to_the_last_second() -> None:
    assert eyes.windows(31) == [(0.0, 31)]
    assert eyes.windows(700) == [(0.0, 300.0), (300.0, 600.0), (600.0, 700)]
    # Too short to cut into shots, and the caller must say so rather than send an empty one.
    assert eyes.windows(1) == []


def test_the_estimate_has_a_floor_because_short_clips_pay_the_loop() -> None:
    assert eyes.estimate_cost_usd(31) == 0.35
    assert abs(eyes.estimate_cost_usd(300) - 0.95) < 1e-9
    # 11 minutes of fast-cut footage measured $1.91; the line must not come in under it.
    assert eyes.estimate_cost_usd(671) >= 1.9
