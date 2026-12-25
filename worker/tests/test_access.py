"""Granting and revoking, where the record has to be part of the act.

The flag alone is expressible by hand and works perfectly. That is the problem: a
hand-written `{allowlisted: true}` produces exactly the unrecorded access that editing a
deployed allowlist could not, because that left a commit. So these tests are mostly about
what the tooling refuses to do.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from vid2lang_worker import access


@dataclass
class FakeDoc:
    id: str
    data: dict

    def to_dict(self) -> dict:
        return self.data

    def get(self) -> FakeDoc:
        return self

    def set(self, patch: dict, merge: bool = False) -> None:
        if merge:
            self.data.update(patch)
        else:
            self.data = dict(patch)


@dataclass
class FakeCollection:
    docs: list[FakeDoc]
    _where: tuple[str, Any] | None = None

    def where(self, filter: Any = None) -> FakeCollection:  # noqa: A002 - matches the real name
        return FakeCollection(self.docs, (filter.field_path, filter.value))

    def stream(self) -> list[FakeDoc]:
        if not self._where:
            return self.docs
        field_path, value = self._where
        return [d for d in self.docs if d.data.get(field_path) == value]

    def document(self, doc_id: str) -> FakeDoc:
        for doc in self.docs:
            if doc.id == doc_id:
                return doc
        created = FakeDoc(doc_id, {})
        self.docs.append(created)
        return created


@dataclass
class FakeDb:
    users: list[FakeDoc] = field(default_factory=list)

    def collection(self, _name: str) -> FakeCollection:
        return FakeCollection(self.users)


def user(uid: str, email: str, **extra: Any) -> FakeDoc:
    return FakeDoc(uid, {"uid": uid, "email": email, "allowlisted": False, **extra})


def test_granting_writes_the_flag_and_its_provenance_together():
    db = FakeDb([user("u1", "reader@example.com")])
    access.grant(db, "reader@example.com", by="cli:tester")

    stored = db.users[0].data
    assert stored["allowlisted"] is True
    assert stored["grantedBy"] == "cli:tester"
    assert "grantedAt" in stored
    # A grant should not leave a stale revocation beside it, which would read as access
    # having been taken away and send somebody looking for why.
    assert stored["revokedBy"] is None and stored["revokedAt"] is None


def test_revoking_records_who_and_keeps_the_grant_history():
    db = FakeDb([user("u1", "reader@example.com", allowlisted=True, grantedBy="cli:tester")])
    access.revoke(db, "reader@example.com", by="cli:someone-else")

    stored = db.users[0].data
    assert stored["allowlisted"] is False
    assert stored["revokedBy"] == "cli:someone-else"
    # Granted-then-revoked, not never-granted.
    assert stored["grantedBy"] == "cli:tester"


def test_an_unknown_address_says_they_must_sign_in_first():
    """Not a defect to work around.

    No uid exists before the first sign-in, so a document invented here would carry the wrong
    id and be shadowed by the real one. Signing in while denied is harmless.
    """
    with pytest.raises(access.AccessError) as raised:
        access.grant(FakeDb([]), "nobody@example.com")
    assert "sign in once" in str(raised.value)


def test_the_owner_cannot_be_granted_or_revoked_from_here():
    # Minutes of recovery for somebody who still has admin credentials, unbounded for
    # somebody who does not. There is no reading of the command where this was the intent.
    db = FakeDb([user("owner", "owner@example.com", allowlisted=True, owner=True)])
    for verb in (access.grant, access.revoke):
        with pytest.raises(access.AccessError) as raised:
            verb(db, "owner@example.com")
        assert "owner account" in str(raised.value)
    assert db.users[0].data["allowlisted"] is True


def test_two_accounts_with_one_address_are_refused():
    db = FakeDb([user("u1", "same@example.com"), user("u2", "same@example.com")])
    with pytest.raises(access.AccessError) as raised:
        access.grant(db, "same@example.com")
    assert "2 accounts" in str(raised.value)


def test_the_address_is_matched_case_insensitively():
    db = FakeDb([user("u1", "reader@example.com")])
    access.grant(db, "  Reader@Example.com  ")
    assert db.users[0].data["allowlisted"] is True


def test_granting_twice_leaves_the_first_record_alone():
    # Otherwise re-running the command rewrites the date access was actually given, which is
    # the one fact the record exists to hold.
    db = FakeDb([user("u1", "reader@example.com")])
    access.grant(db, "reader@example.com", by="cli:first")
    access.grant(db, "reader@example.com", by="cli:second")
    assert db.users[0].data["grantedBy"] == "cli:first"


def test_the_operator_is_named_differently_from_the_parameter():
    # The record has to distinguish "the deployed configuration let them in" from "a person
    # decided to let them in", and two strings that both read as prose would not.
    assert access.operator().startswith("cli:")
    assert access.operator() != "allowlist parameter"
