"""How many videos an engine has declined, and which of them are finished with.

This number decides something, which is why it is a first-class read rather than a query
somebody writes when they need it: if content blocks turn out to be rare, the ladder (free
report, one retry, manual escalation) is the whole answer. If they recur at a rate that
matters, a frames-plus-transcript arm on another vendor becomes worth its 2-10x cost. Nobody
can judge that from three incidents, and a number nobody can find is a number nobody uses.

Read by `doctor` and printed at worker startup.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from google.cloud import firestore

from .log import get

log = get(__name__)


@dataclass
class BlockCensus:
    """Videos carrying a content block, split by what can still be done about them."""

    #: Blocked and the one retry has also been declined. Nothing automatic will try again.
    settled: int = 0
    #: Blocked, with the retry still to come.
    pending_retry: int = 0
    #: Count per reason, so prohibited content and recitation can be told apart — they have
    #: different remedies and only one of them responds to rewording.
    by_reason: dict[str, int] = field(default_factory=dict)
    #: The video ids, so the number can be checked rather than believed.
    video_ids: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.settled + self.pending_retry

    def summary(self) -> str:
        """One line, for a log or `doctor`."""
        if not self.total:
            return "none"
        reasons = ", ".join(f"{n} {name}" for name, n in sorted(self.by_reason.items()))
        return (
            f"{self.total} video(s) — {self.settled} settled, "
            f"{self.pending_retry} awaiting retry ({reasons})"
        )


def census(db: Any, engine: str = "gemini") -> BlockCensus:
    """Count the videos `engine` has declined.

    **One equality filter and nothing else, deliberately.** A `where` plus an `order_by`
    needs its own composite index, and this project has already had a startup summary take
    the worker down by requiring an index that was not deployed — the same reason
    `TaskQueue.pending` sorts in Python. Firestore indexes map subfields automatically, so
    `contentBlock.engine ==` resolves on the single-field index that exists by default;
    verified against production on 2026-10-09, where it returns cleanly.

    Returns an empty census rather than raising. Every caller is a status read, and a status
    read must never be the reason the worker will not start.
    """
    out = BlockCensus()
    try:
        stream = (
            db.collection("videos")
            .where(filter=firestore.FieldFilter("contentBlock.engine", "==", engine))
            .stream()
        )
        for doc in stream:
            block = (doc.to_dict() or {}).get("contentBlock") or {}
            if block.get("settled"):
                out.settled += 1
            else:
                out.pending_retry += 1
            reason = str(block.get("reason") or "unknown")
            out.by_reason[reason] = out.by_reason.get(reason, 0) + 1
            out.video_ids.append(doc.id)
    except Exception:  # noqa: BLE001 - a census must never stop the worker starting
        log.warning("could not count content blocks; continuing", exc_info=True)
        return BlockCensus()
    out.video_ids.sort()
    return out


@dataclass
class UnreadableTranscripts:
    """Videos whose stored transcript the Cloud Functions cannot parse.

    A second census, for the same reason as the first: the fault was already being recorded
    — nineteen ERROR lines in Cloud Logging on 2026-10-14 — and nobody saw one, because
    nothing a person opens had changed. `onTranscriptReady` now writes
    `transcriptReadError` onto the video, and this is what puts it in front of someone.

    **A schema mismatch here means reports are silently stale**, which is worse than a report
    that is missing: a stale one looks finished.
    """

    video_ids: list[str] = field(default_factory=list)
    schema_mismatches: int = 0
    #: One example detail, which names the offending field path.
    example: str | None = None

    @property
    def total(self) -> int:
        return len(self.video_ids)

    def summary(self) -> str:
        if not self.total:
            return "none"
        parts = [f"{self.total} video(s) whose stored transcript cannot be parsed"]
        if self.schema_mismatches:
            parts.append(f"{self.schema_mismatches} a schema mismatch — reports are STALE")
        if self.example:
            parts.append(f"e.g. {self.example[:120]}")
        return "; ".join(parts)


def unreadable_transcripts(db: Any) -> UnreadableTranscripts:
    """Videos carrying a `transcriptReadError`.

    Same single-equality-filter discipline as `census`: `transcriptReadError.schemaMismatch`
    is a map subfield, which Firestore indexes automatically, and a `where` plus an
    `order_by` would need a composite index this must never depend on. Swallows its own
    failure for the same reason — a status read must not stop the worker starting.
    """
    out = UnreadableTranscripts()
    try:
        for doc in db.collection("videos").stream():
            err = (doc.to_dict() or {}).get("transcriptReadError")
            if not err:
                continue
            out.video_ids.append(doc.id)
            if err.get("schemaMismatch"):
                out.schema_mismatches += 1
            if out.example is None:
                out.example = str(err.get("detail") or "")
    except Exception:  # noqa: BLE001 - a census must never stop the worker starting
        log.warning("could not count unreadable transcripts; continuing", exc_info=True)
        return UnreadableTranscripts()
    out.video_ids.sort()
    return out
