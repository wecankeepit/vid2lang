"""Who may answer for whom: the plan, and that nothing changes for the owner until they connect.

The plan table is `docs/MULTI-USER.md` §2 and `packages/shared/src/router.ts`'s `inferencePlan`.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from openrouter_fakes import FakeDb, FakeKms, Net, seal

from vid2lang_worker import router as r
from vid2lang_worker import router_openrouter as ro
from vid2lang_worker import routing

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
FUTURE = NOW + timedelta(days=30)
PAST = NOW - timedelta(days=1)
OR_CONN = {"label": "vid2lang", "limitUsd": 10, "expiresAt": None, "connectedAt": NOW}
BLOOM_CONN = {"endpoint": "https://b/v1", "machineId": "laptop", "connectedAt": NOW}


class Bloom:
    """A bloomwinnow backend stand-in that answers from a script."""

    name = "bloomwinnow"

    def __init__(self, *answers: r.Answer) -> None:
        self.answers = list(answers)
        self.asked = 0

    def ask(self, ask: r.Ask) -> r.Answer:
        self.asked += 1
        return self.answers.pop(0)

    def read(self, answer: r.Answer, wait_s: int) -> r.Answer:
        return answer

    def measure(self, ask: r.Ask) -> r.Estimate:
        raise AssertionError


def given_router(*answers: r.Answer) -> tuple[r.Router, Bloom]:
    bloom = Bloom(*answers)
    return r.Router({"bloomwinnow": bloom}), bloom  # type: ignore[dict-item]


class Counting:
    def __init__(self) -> None:
        self.calls = 0
        self.kms = FakeKms()

    def __call__(self, wrapped: bytes, aad: bytes) -> bytes:
        self.calls += 1
        return self.kms.unwrap(wrapped, aad)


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


class TestThePlanTable:
    @pytest.mark.parametrize(
        ("connections", "route", "online", "bucket", "plan"),
        [
            ({"openrouter": OR_CONN}, "auto", True, "i", ["openrouter"]),
            ({"bloomwinnow": BLOOM_CONN}, "auto", True, "ii", ["bloomwinnow"]),
            ({"openrouter": OR_CONN, "bloomwinnow": BLOOM_CONN}, "auto", True, "iii",
             ["bloomwinnow", "openrouter"]),
            ({"openrouter": OR_CONN, "bloomwinnow": BLOOM_CONN}, "openrouter", True, "iii",
             ["openrouter"]),
            ({"openrouter": OR_CONN, "bloomwinnow": BLOOM_CONN}, "auto", False, "iii",
             ["openrouter"]),
            ({}, "auto", True, "none", []),
        ],
    )
    def test_section_two_of_the_design(
        self, connections: dict[str, Any], route: str, online: bool, bucket: str, plan: list[str]
    ) -> None:
        user = {"connections": connections, "settings": {"inferenceRoute": route}}
        got = routing.plan_for(user, now=NOW, machine_online=online)
        assert (got.bucket, got.inference) == (bucket, plan)

    def test_the_toggle_means_nothing_outside_bucket_iii(self) -> None:
        for connections in ({"openrouter": OR_CONN}, {"bloomwinnow": BLOOM_CONN}):
            user = {"connections": connections, "settings": {"inferenceRoute": "openrouter"}}
            assert routing.plan_for(user, now=NOW).inference == routing.plan_for(
                {"connections": connections}, now=NOW
            ).inference

    def test_the_owner_is_bucket_ii_with_nothing_connected(self) -> None:
        got = routing.plan_for(OWNER, now=NOW)
        assert (got.bucket, got.inference) == ("ii", ["bloomwinnow"])

    def test_the_owner_who_connects_openrouter_becomes_bucket_iii(self) -> None:
        got = routing.plan_for({**OWNER, "connections": {"openrouter": OR_CONN}}, now=NOW)
        assert (got.bucket, got.inference) == ("iii", ["bloomwinnow", "openrouter"])

    @pytest.mark.parametrize("expires", [PAST, NOW, "garbage", {"x": 1}])
    def test_an_expired_or_unreadable_expiry_is_not_a_connection(self, expires: Any) -> None:
        conn = {**OR_CONN, "expiresAt": expires}
        assert routing.plan_for({"connections": {"openrouter": conn}}, now=NOW).bucket == "none"

    @pytest.mark.parametrize("expires", [FUTURE, FUTURE.isoformat(), FUTURE.timestamp() * 1000])
    def test_a_future_expiry_in_any_stored_shape_is_valid(self, expires: Any) -> None:
        conn = {**OR_CONN, "expiresAt": expires}
        assert routing.plan_for({"connections": {"openrouter": conn}}, now=NOW).bucket == "i"


class TestNothingChangesForTheOwnerUntilTheyConnect:
    def test_the_given_router_comes_back_untouched_and_nothing_else_is_opened(self) -> None:
        given, _ = given_router()
        unwrap = Counting()
        db = world(OWNER, "owner-uid")
        got = routing.router_for(None, db, given, unwrap=unwrap, now=NOW)
        assert got is given
        assert unwrap.calls == 0
        assert db.stores.keys() <= {"users"}, "no key store, no ledger, nothing but the user"

    def test_a_task_that_names_the_owner_is_the_same(self) -> None:
        given, _ = given_router()
        db = world(OWNER, "owner-uid")
        assert routing.router_for(None, db, given, uid="owner-uid", now=NOW) is given

    def test_an_unreadable_owner_leaves_the_given_router_alone(self) -> None:
        given, _ = given_router()

        class Broken:
            def collection(self, *_a: Any) -> Any:
                raise RuntimeError("firestore down")

            def document(self, *_a: Any) -> Any:
                raise RuntimeError("firestore down")

        assert routing.router_for(None, Broken(), given, now=NOW) is given

    def test_no_given_router_stays_none_for_the_owner(self) -> None:
        assert routing.router_for(None, world(OWNER, "owner-uid"), None, now=NOW) is None

    def test_an_expired_openrouter_key_changes_nothing(self) -> None:
        conn = {**OR_CONN, "expiresAt": PAST}
        db = world({**OWNER, "connections": {"openrouter": conn}}, "owner-uid")
        given, _ = given_router()
        assert routing.router_for(None, db, given, now=NOW) is given


class TestOnceTheOwnerConnectsOpenRouter:
    def owner_db(self, **user: Any) -> FakeDb:
        user = {**OWNER, "connections": {"openrouter": OR_CONN}, **user}
        return world(user, "owner-uid")

    def test_bloomwinnow_first_openrouter_last_and_the_same_bloomwinnow_backend(self) -> None:
        given, bloom = given_router()
        got = routing.router_for(None, self.owner_db(), given, now=NOW)
        assert got is not None and got.route == "bloomwinnow->openrouter"
        assert got.backend_named("bloomwinnow") is given.backend_named("bloomwinnow")
        assert isinstance(got.backend_named("openrouter"), ro.OpenRouterBackend)

    def test_the_toggle_sends_ai_straight_to_openrouter(self) -> None:
        db = self.owner_db(settings={"inferenceRoute": "openrouter"})
        given, _ = given_router()
        got = routing.router_for(None, db, given, now=NOW)
        assert got is not None and got.route == "openrouter"

    def test_the_monthly_cap_comes_from_the_connection_or_defaults_to_ten(self) -> None:
        for stored, expected in ((None, 10.0), (4, 4.0), (0, 0.0), (-1, 10.0), ("x", 10.0)):
            conn = {**OR_CONN, **({"monthlyCapUsd": stored} if stored is not None else {})}
            db = world({**OWNER, "connections": {"openrouter": conn}}, "owner-uid")
            got = routing.router_for(None, db, given_router()[0], now=NOW)
            assert got is not None
            backend = got.backend_named("openrouter")
            assert backend._cap == expected  # type: ignore[union-attr]

    def test_end_to_end_a_month_cap_on_bloomwinnow_goes_on_and_is_ledgered_to_the_user(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        net = Net()
        monkeypatch.setattr(ro.urllib.request, "urlopen", net)
        unwrap = Counting()
        db = self.owner_db()
        db.document("users/owner-uid/connectionKeys/openrouter").set(
            seal(unwrap.kms, "owner-uid", "openrouter", "sk-or-v1-owner-key")
        )
        month_cap = r.Answer(
            status=r.STATUS_FAILED, finished=True, reason="month_cap", declined=True
        )
        given, bloom = given_router(month_cap)
        router = routing.router_for(
            None, db, given, unwrap=unwrap, task_id="t1", run_id="run1", now=NOW
        )
        assert router is not None
        # The shipped table is empty on purpose; give this user one model for the ask.
        router.backend_named("openrouter")._models = {  # type: ignore[union-attr]
            ("standard", "text"): ro.Model("acme/text-1", 1e-6, 2e-6)
        }
        reply = {
            "id": "gen-1",
            "choices": [{"finish_reason": "stop", "message": {"content": "hello"}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 1, "cost": 0.001},
        }
        net.on("POST", ro.BASE_URL + "/chat/completions", (200, reply))
        net.on("GET", ro.BASE_URL + "/generation", (200, {"data": {"total_cost": 0.0011}}))
        ask = r.Ask(
            prompt="hi",
            need=r.Need(),
            spend=r.Spend(allow_paid=True, ceiling_usd=1.0),
            request_id="rid-e2e",
        )
        answer = router.ask(ask)
        assert answer.answer == "hello" and answer.backend == "openrouter"
        assert (answer.cost_usd, answer.cost_complete) == (0.0011, True)
        assert bloom.asked == 1 and unwrap.calls == 1
        assert list(db.store("users/owner-uid/spend")) == ["rid-e2e"]
        assert net.sent[0].headers["authorization"] == "Bearer sk-or-v1-owner-key"
        assert db.store("users/someone-else/spend") == {}


class TestAnotherUser:
    def test_bucket_i_never_rides_on_the_owners_bloomwinnow(self) -> None:
        db = world({"connections": {"openrouter": OR_CONN}})
        given, bloom = given_router()
        got = routing.router_for(None, db, given, uid="u1", now=NOW)
        assert got is not None and got.route == "openrouter"
        assert got.backend_named("bloomwinnow") is None

    def test_bucket_iii_for_a_non_owner_still_skips_the_owners_bloomwinnow(self) -> None:
        db = world({"connections": {"openrouter": OR_CONN, "bloomwinnow": BLOOM_CONN}})
        got = routing.router_for(None, db, given_router()[0], uid="u1", now=NOW)
        assert got is not None and got.route == "openrouter"

    def test_bucket_ii_for_a_non_owner_gets_no_router_rather_than_the_owners(self) -> None:
        db = world({"connections": {"bloomwinnow": BLOOM_CONN}})
        assert routing.router_for(None, db, given_router()[0], uid="u1", now=NOW) is None

    def test_a_user_with_nothing_connected_gets_no_router(self) -> None:
        assert routing.router_for(None, world({}), given_router()[0], uid="u1", now=NOW) is None

    def test_a_user_document_that_is_not_there_leaves_the_given_router(self) -> None:
        given, _ = given_router()
        assert routing.router_for(None, world(None), given, uid="ghost", now=NOW) is given
