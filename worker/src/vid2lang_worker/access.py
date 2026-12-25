"""Granting and revoking access, with the record attached to the act.

Access used to be granted by editing `ALLOWLIST_EMAILS` and deploying, and one of the
arguments for that was the commit it left behind: "who can see this, and since when" was
answerable from a git log. Granting in Firestore instead keeps other people's email addresses
out of a repository's permanent history — but it removes that record, so the record has to be
written deliberately.

**Which is why this exists rather than a hand-written Firestore update.** The most likely
thing anyone would type by hand is `{allowlisted: true}`, which works perfectly and produces
exactly the unrecorded access the commit trail was there to prevent. `doctor` would then
print "granted unrecorded by unrecorded", which is an audit trail reporting its own absence.
So the flag and its provenance are written together here, and a grant without provenance is
not expressible through this project's own tooling.
"""

from __future__ import annotations

import getpass
import socket
from dataclasses import dataclass
from typing import Any

from .log import get

log = get("access")


class AccessError(RuntimeError):
    """Why the change was refused, in terms someone can act on."""


@dataclass
class Account:
    uid: str
    email: str
    allowlisted: bool
    owner: bool


def operator() -> str:
    """Who is making this change.

    A person, named as one, and deliberately different in shape from `"allowlist parameter"`:
    the point of the record is to tell "the deployed configuration let them in" from "somebody
    decided to let them in", and two strings that both look like prose would not.
    """
    return f"cli:{getpass.getuser()}@{socket.gethostname()}"


def find(db: Any, email: str) -> Account:
    """The one account with this address.

    Refuses when there is no document rather than creating one. A user document is created by
    the sign-in trigger and keyed by the uid Firebase Auth assigns, which does not exist until
    that person has signed in once — so a document invented here would have the wrong id and
    would be shadowed by the real one the moment they arrived.

    That is not an obstacle to work around: signing in before being granted anything is
    harmless. Neither blocking function throws, so the sign-in succeeds, the document is
    created with `allowlisted: false`, and the security rules deny everything. They see an
    empty application, which is exactly what someone with no access should see.
    """
    from google.cloud import firestore  # noqa: PLC0415 - optional dependency, as elsewhere

    wanted = email.strip().lower()
    found = [
        doc
        for doc in db.collection("users")
        .where(filter=firestore.FieldFilter("email", "==", wanted))
        .stream()
    ]

    if not found:
        raise AccessError(
            f"no account for {wanted}. They have to sign in once before they can be granted "
            f"anything — the user document is keyed by the uid Firebase Auth assigns, and "
            f"that does not exist until then. Signing in while denied is harmless: they will "
            f"see an empty app and nothing else."
        )
    if len(found) > 1:
        ids = ", ".join(d.id for d in found)
        raise AccessError(f"{len(found)} accounts carry the address {wanted} ({ids}).")

    doc = found[0]
    data = doc.to_dict() or {}
    return Account(
        uid=doc.id,
        email=str(data.get("email") or wanted),
        allowlisted=bool(data.get("allowlisted")),
        owner=bool(data.get("owner")),
    )


def _refuse_if_owner(account: Account, verb: str) -> None:
    """The owner's own flag is not changeable from here.

    Locking the owner out of their own archive with a mistyped address is minutes of recovery
    for somebody who still has admin credentials and an unbounded amount for somebody who does
    not. There is no reading of this command where doing it was the intent.
    """
    if account.owner:
        raise AccessError(
            f"refusing to {verb} {account.email}: that is the owner account. Changing its "
            f"access from here has no sensible use and one very bad outcome."
        )


def grant(db: Any, email: str, by: str | None = None) -> Account:
    """Allowlist an account and record who did it and when, in one write."""
    from google.cloud import firestore  # noqa: PLC0415

    account = find(db, email)
    _refuse_if_owner(account, "grant")

    if account.allowlisted:
        log.info("%s already has access; leaving the existing record alone", account.email)
        return account

    db.collection("users").document(account.uid).set(
        {
            "allowlisted": True,
            "grantedBy": by or operator(),
            "grantedAt": firestore.SERVER_TIMESTAMP,
            # Cleared, not left behind: a stale revocation beside a live grant reads as
            # though access had been taken away and would send someone looking for why.
            "revokedBy": None,
            "revokedAt": None,
        },
        merge=True,
    )
    log.info("granted access to %s (%s)", account.email, account.uid)
    return account


def revoke(db: Any, email: str, by: str | None = None) -> Account:
    """Remove access and record that too."""
    from google.cloud import firestore  # noqa: PLC0415

    account = find(db, email)
    _refuse_if_owner(account, "revoke")

    if not account.allowlisted:
        log.info("%s already has no access", account.email)
        return account

    db.collection("users").document(account.uid).set(
        {
            "allowlisted": False,
            "revokedBy": by or operator(),
            "revokedAt": firestore.SERVER_TIMESTAMP,
        },
        merge=True,
    )
    log.info("revoked access for %s (%s)", account.email, account.uid)

    # The one way this does not stick, said every time rather than discovered once. Sign-in
    # reconciliation grants from two sources and revokes from neither, so an address still in
    # ALLOWLIST_EMAILS is granted again the next time that person signs in. The asymmetry is
    # deliberate — it is what makes granting here real — and this is its cost.
    log.warning(
        "if %s is also in ALLOWLIST_EMAILS, sign-in will grant them again: "
        "remove them from the parameter and redeploy as well",
        account.email,
    )
    return account


def accounts(db: Any) -> list[dict]:
    """Every user document, for `doctor` to print. Ordered by address for a stable list."""
    rows = []
    for doc in db.collection("users").stream():
        data = doc.to_dict() or {}
        rows.append({"uid": doc.id, **data})
    return sorted(rows, key=lambda r: str(r.get("email") or r["uid"]).lower())
