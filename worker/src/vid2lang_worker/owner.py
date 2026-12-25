"""Who "the owner" is, now that more than one account can sign in.

The counterpart of ``functions/src/lib/owner.ts`` and the same argument. Four settings this
worker reads are properties of *this machine and this deployment* rather than preferences of
whoever is signed in: how many Whisper runs to do at once, which Whisper model, the monthly
spend cap, and which Google Drive folder to copy reports into. Every one was read as
``users.limit(1)`` — correct while exactly one account existed, arbitrary the moment a second
did, and the kind of arbitrary that changes whose Drive gets written to without anything
having been edited.

**This refuses rather than choosing when the answer is not exactly one.** Taking the first
match would be the same defect with a new field name. Refusing is safe here: the budget is
already built to hold rather than spend when it cannot be evaluated, and the Drive sync parks
with a readable reason on the report.
"""

from __future__ import annotations

from typing import Any

from .log import get

log = get("owner")


class OwnerError(RuntimeError):
    """Why the owner could not be determined, in terms someone can act on."""


def owner(db: Any) -> tuple[str, dict]:
    """The uid and document of the one account flagged ``owner: true``.

    Deliberately without a ``limit``: the limit is what would hide a second owner, and a
    second owner is the thing worth being told about.
    """
    from google.cloud import firestore  # noqa: PLC0415 - optional dependency, as elsewhere

    found = list(
        db.collection("users").where(filter=firestore.FieldFilter("owner", "==", True)).stream()
    )

    if not found:
        raise OwnerError(
            "no user document carries `owner: true`, so there is no account to read the "
            "spend cap, the Whisper settings or the Drive folder from. Set the flag on the "
            "account that owns this deployment; it cannot be set from the app, by design."
        )
    if len(found) > 1:
        ids = ", ".join(d.id for d in found)
        raise OwnerError(
            f"{len(found)} user documents carry `owner: true` ({ids}). Refusing to choose "
            f"between them: whose cap is enforced and whose Drive is written to must not "
            f"depend on query order."
        )

    return found[0].id, (found[0].to_dict() or {})


def settings(db: Any) -> dict:
    """The owner's settings, or an empty dict when they cannot be read.

    For callers that already treat a missing setting as "use the default" and would rather
    carry on than stop — the Whisper concurrency falls back to two, the model size to
    large-v3. The callers where guessing would be unsafe call `owner` and let it raise.
    """
    try:
        return (owner(db)[1].get("settings") or {}) if db is not None else {}
    except Exception as error:  # noqa: BLE001 - a settings lookup must not stop the worker
        log.warning("could not read owner settings, using defaults: %s", error)
        return {}
