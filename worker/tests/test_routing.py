"""Who may answer for whom: a user's own OpenRouter connection, or no router at all."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from openrouter_fakes import FakeDb

from vid2lang_worker import routing

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
FUTURE = NOW + timedelta(days=30)
PAST = NOW - timedelta(days=1)
OR_CONN = {"label": "vid2lang", "limitUsd": 10, "expiresAt": None, "connectedAt": NOW}


def world(user: dict[str, Any] | None, uid: str = "u1", *, key: bool = True) -> FakeDb:
    """A user, and (by default) a key envelope behind their OpenRouter connection, if any.

    The envelope's contents are not read by routing, only that one exists; `key=False` is the
    user who connected on paper and has nothing stored.
    """
    db = FakeDb()
    if user is not None:
        db.document(f"users/{uid}").set(user)
        if key and (user.get("connections") or {}).get("openrouter"):
            db.document(f"users/{uid}/connectionKeys/openrouter").set({"v": 1})
    return db


OWNER = {"owner": True, "email": "a@example.com"}


class TestTheRouter:
    def test_a_connected_user_gets_openrouter(self) -> None:
        db = world({"connections": {"openrouter": OR_CONN}})
        got = routing.router_for(None, db, uid="u1", now=NOW)
        assert got is not None and got.route == "openrouter"

    def test_a_task_that_names_no_one_is_the_owners(self) -> None:
        db = world({**OWNER, "connections": {"openrouter": OR_CONN}}, "owner-uid")
        assert routing.router_for(None, db, now=NOW) is not None

    def test_the_monthly_cap_comes_from_the_connection_or_defaults_to_ten(self) -> None:
        for stored, expected in ((None, 10.0), (4, 4.0), (0, 0.0), (-1, 10.0), ("x", 10.0)):
            conn = {**OR_CONN, **({"monthlyCapUsd": stored} if stored is not None else {})}
            db = world({**OWNER, "connections": {"openrouter": conn}}, "owner-uid")
            got = routing.router_for(None, db, now=NOW)
            assert got is not None
            assert got._backend._cap == expected  # type: ignore[attr-defined]

    @pytest.mark.parametrize("user", [None, {}, OWNER])
    def test_a_user_with_nothing_connected_or_no_document_gets_no_router(self, user: Any) -> None:
        assert routing.router_for(None, world(user), uid="u1", now=NOW) is None

    @pytest.mark.parametrize("expires", [PAST, PAST.isoformat(), "not a date"])
    def test_an_expired_or_unreadable_expiry_is_not_a_connection(self, expires: Any) -> None:
        db = world({"connections": {"openrouter": {**OR_CONN, "expiresAt": expires}}})
        assert routing.router_for(None, db, uid="u1", now=NOW) is None

    @pytest.mark.parametrize("expires", [FUTURE, FUTURE.isoformat(), FUTURE.timestamp() * 1000])
    def test_a_future_expiry_in_any_stored_shape_is_valid(self, expires: Any) -> None:
        db = world({"connections": {"openrouter": {**OR_CONN, "expiresAt": expires}}})
        assert routing.router_for(None, db, uid="u1", now=NOW) is not None

    def test_a_user_that_cannot_be_read_gets_no_router(self) -> None:
        class Broken:
            def document(self, _p: str) -> Any:
                raise RuntimeError("blip")

        assert routing.router_for(None, Broken(), uid="u1", now=NOW) is None
