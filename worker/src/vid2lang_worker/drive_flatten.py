"""Flattening the Drive copy into one file per video, named for a person reading a list.

The Drive folder grew the mirror's layout — `{channel}/{title}.{engine}.pdf` — because the
mirror is a corpus you grep and the two may as well share one convention. Drive is not that.
It is a folder somebody opens, sorts by name, and reads down. Twenty channel folders holding
one file each is filing that hides its contents, and `.gemini.pdf` names an implementation
detail of ours in somebody else's Drive.

So: flat, one file per video, `[Author] [year] [title].pdf`.

Three rules come out of that sentence and each one is a decision, not a formatting detail.

**One file per video, not one per report.** Six videos here have both a Gemini and a Twelve
Labs report. Two files of the same talk, distinguished by a suffix naming our vendor, is not
something to hand a reader — so the preference order picks one and the other is trashed.

**Rename, never re-upload.** The file id is what a saved link resolves; a delete-and-recreate
would break every link already pasted somewhere, silently, for a cosmetic change. So this
plans `rename`, and moves parents in the same call, and the id survives.

**Nothing is guessed.** A video with no publication date has no year, and there is no year to
put in its name — so it is reported and skipped, not given a plausible one. A name this
module cannot build is a row for a person to look at.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

#: Which report survives when a video has more than one. Gemini first because it is the arm
#: with the transcript floor behind it and the one every video has; `free` last because it is
#: a preview of the paid thing and loses to either.
PREFERENCE = ("gemini", "twelvelabs", "free")

#: The ceiling a name is allowed to reach before its title is cut at a word boundary.
#:
#: It was 120, and at 120 ten of the forty-nine names lost words — all of them from the one
#: channel whose name is forty-seven characters long. Measured across the whole archive the
#: numbers settle it: at 120, ten truncated; at 160, none; the longest real name is 150. So
#: the cap was the problem and not the titles, and truncation at 120 was solving a problem
#: this archive does not have while destroying words nothing recovers.
#:
#: 160 keeps a name quotable and stays well inside the 255 *bytes* a filesystem will take —
#: bytes, not characters, which matters because these titles have accented letters in them
#: and a 160-character Spanish title is longer than 160 bytes. The cut stays as a floor for a
#: title nobody has written yet, and nothing is ever cut silently.
MAX_NAME = 160

#: Words that stay lower case inside a channel name when they are not the first word.
#:
#: `AI Evaluation Programme Capabilities and Safety` reads; `... Capabilities And Safety`
#: reads like a form. A closed list rather than a length rule, because `AI` and `vs` are both
#: short and only one of them is a joining word.
SMALL_WORDS = frozenset(
    ["a", "an", "and", "as", "at", "but", "by", "for", "in", "of", "on", "or", "the", "to",
     "vs", "with"]
)


def _strip_marks(text: str) -> str:
    """Fold the typographic characters a title picks up from YouTube into plain ones.

    Not a general transliteration: accented letters stay accented, because a Spanish title
    stripped to ASCII is a worse name than one with an á in it. This only touches the
    punctuation that arrives as a lookalike — a channel here is called `Theo - t3․gg`, whose
    dot is U+2024 ONE DOT LEADER and not a full stop, and curly quotes come in the same way.
    """
    return unicodedata.normalize("NFKC", text)


def _clean(text: str) -> str:
    """Letters, digits and single spaces. Everything else goes.

    Punctuation stripped rather than replaced with a space would run words together
    (`iPhone 18 Pro/Duo` -> `prodduo`), so it becomes a space and the spaces are collapsed.
    Emoji are not punctuation but are equally unwanted in a filename, and fall out of the
    same rule: keep what is a letter or a digit, drop what is not.
    """
    folded = _strip_marks(text)
    kept = "".join(ch if (ch.isalnum() or ch.isspace()) else " " for ch in folded)
    return re.sub(r"\s+", " ", kept).strip()


def author(channel: str) -> str:
    """The channel, title cased — but only the words that were not styled to begin with.

    A plain `.title()` mangles exactly the names most worth keeping: `valgrAI` becomes
    `Valgrai`, `BETNetworks` becomes `Betnetworks`, `t3gg` becomes `T3Gg`. Those capitals are
    the author's own and carry information; the ones this fixes are the accidents of a
    channel typed in lower case. So a word containing a capital already is left exactly as it
    is, and only an all-lowercase word is lifted.

    Joining words stay down unless they lead. That rule is deliberately checked *after* the
    styled-word rule and not before, so the two cannot fight: a channel that writes `And`
    with a capital has said something about its own name and keeps it, while the `and` in
    `AI Evaluation Programme: Capabilities and Safety` was already lower case and stays that
    way rather than being lifted into a word the author never wrote.
    """
    cleaned = _clean(channel)
    if not cleaned:
        return ""
    def as_written(index: int, word: str) -> bool:
        """Whether this word is already what it should be, and why."""
        styled = any(c.isupper() for c in word)
        joining = bool(index) and word in SMALL_WORDS
        return styled or joining

    words = cleaned.split(" ")
    return " ".join(
        word if as_written(index, word) else word.capitalize()
        for index, word in enumerate(words)
    )


def year(published_at: str | None) -> str | None:
    """The publication year, or None if there is not one to be had.

    Three formats are in the data and all three are real, because three ingestion paths wrote
    them: `20260326` from yt-dlp, which writes `YYYYMMDD`; `2026-05-26`; and
    `2026-05-18T14:45:42Z` from the YouTube Data API's `snippet.publishedAt`.

    The third one is why this function refuses instead of slicing. Written to take the first
    four characters it would have been right about all three and about anything else too,
    including a field that is not a date at all. Written to refuse, it got the third format
    wrong on the first run of the dry run — visibly, as twenty-one rows saying "publication
    date is missing" for videos that plainly had one. A guess would have been silent.
    """
    value = (published_at or "").strip()
    match = re.match(r"^(\d{4})(?:\d{4}|-\d{2}-\d{2}(?:[T ].*)?)?$", value)
    if not match:
        return None
    found = int(match.group(1))
    # A year outside this range is a parse that happened to succeed on something that is not
    # a date. YouTube did not exist before 2005 and a video is not published in 2200.
    return match.group(1) if 2005 <= found <= 2100 else None


def rank(engine: str) -> int:
    """Where an engine sits in the preference order; unknown engines come last.

    Module level rather than a closure inside `plan`, because the sync has to answer the
    same question on every sweep — which of a video's reports is the one that belongs in
    Drive — and two implementations of one preference order is how a migration and the thing
    that maintains it come to disagree about what is correct.
    """
    return PREFERENCE.index(engine) if engine in PREFERENCE else len(PREFERENCE)


@dataclass(frozen=True)
class Named:
    name: str
    truncated: bool


def file_name(channel: str, title: str, published_at: str | None) -> Named | None:
    """`[Author] [year] [title].pdf`, or None when a part of it cannot be known.

    Author title cased, title lower cased, punctuation stripped from both. The asymmetry is
    deliberate and is what makes a sorted listing readable: the author is the sort key and
    reads as a name, the title is the body and reads as prose.
    """
    who = author(channel)
    when = year(published_at)
    what = _clean(title).lower()
    if not (who and when and what):
        return None

    prefix = f"{who} {when} "
    room = MAX_NAME - len(prefix)
    truncated = len(what) > room
    if truncated:
        # At a word boundary: a name cut mid-word reads as a corrupted file rather than a
        # long one. `rsplit` on the last space inside the budget, falling back to a hard cut
        # for a title with no spaces in it at all.
        head = what[:room]
        what = head.rsplit(" ", 1)[0] if " " in head else head
    return Named(name=f"{prefix}{what}.pdf", truncated=truncated)


def flat_names(wanted: dict[str, Named]) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Final names for a set of videos, with contested ones qualified by video id.

    The flat scheme dropped the thing that used to keep two videos apart. Under the mirror's
    layout the engine and the channel folder were in the path; flat, a name is the author,
    the year and the title, and none of those identify a video. A channel that reuploads a
    talk under the same title in the same year produces one name for two files — and Drive,
    unlike a filesystem, will hold both of them under it without complaining, which means the
    failure is two indistinguishable rows in somebody's folder rather than an error.

    So the same rule the mirror settled on, for the same reason: when a name is contested,
    *every* claimant takes the longer form. Awarding the short name to one of them would make
    it depend on iteration order and would leave a file whose name implies it is the only
    report of that title.

    Returns the names, and the contested ones with the videos that wanted them — because the
    migration shows that list to a person and the sweep only logs it, and those are two ways
    of surfacing one fact rather than two rules.
    """
    counts: dict[str, int] = {}
    for named in wanted.values():
        counts[named.name] = counts.get(named.name, 0) + 1

    names: dict[str, str] = {}
    contested: dict[str, list[str]] = {}
    for video_id, named in wanted.items():
        if counts[named.name] > 1:
            stem = named.name.removesuffix(".pdf")
            # A dot before the extension, the same shape the mirror uses, so the qualifier
            # reads as a qualifier and not as the last two words of the title.
            names[video_id] = f"{stem}.{video_id}.pdf"
            contested.setdefault(named.name, []).append(video_id)
        else:
            names[video_id] = named.name
    return names, {name: sorted(ids) for name, ids in contested.items()}


@dataclass(frozen=True)
class Report:
    """One report document, in the terms this plan needs."""

    doc_id: str
    video_id: str
    engine: str
    channel: str
    title: str
    published_at: str | None
    drive_file_id: str | None


@dataclass(frozen=True)
class Rename:
    doc_id: str
    video_id: str
    drive_file_id: str
    new_name: str
    truncated: bool


@dataclass(frozen=True)
class Removal:
    doc_id: str
    video_id: str
    engine: str
    drive_file_id: str
    reason: str


@dataclass(frozen=True)
class Skipped:
    doc_id: str
    video_id: str
    engine: str
    reason: str


@dataclass
class Plan:
    renames: list[Rename] = field(default_factory=list)
    removals: list[Removal] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)
    #: Names more than one video wanted, and which videos wanted them. Every one of those
    #: files takes the longer form — this is the record of it, shown rather than buried,
    #: because a qualified name is correct but is not what somebody expects to see.
    contested: dict[str, list[str]] = field(default_factory=dict)

    @property
    def runnable(self) -> bool:
        """Whether no two files would end up sharing a name.

        Kept as a real check rather than dropped once the disambiguator went in. It should
        always be true now, which is exactly why it is worth asserting: the thing that makes
        it true is twenty lines of my own code, and a plan that quietly renamed two files to
        one name would be discovered by a person looking at their folder.
        """
        names = [rename.new_name for rename in self.renames]
        return len(names) == len(set(names))


def plan(reports: list[Report], remove: dict[str, str] | None = None) -> Plan:
    """Work out every rename and every removal, and refuse to hide a problem in either.

    Nothing here touches Drive or Firestore. The whole point is that the answer can be read
    before anything happens, which means this function has to be able to produce it from a
    snapshot — and that it is the same function the migration runs, so what was reviewed is
    what executes.

    `remove` maps a video id to the reason its Drive copies should leave entirely, and it is
    an argument rather than a rule for a reason worth stating. Three of these files are our
    own deploy-check uploads sitting in somebody's personal Drive, and every one of them has
    the channel `Uploads` — so `channel == "Uploads"` looks like the rule that identifies
    them. It is not: it is the channel every file *the owner* uploads will also have, and a rule
    that trashed those would be a very quiet disaster. The three are litter because of where
    they came from, which is a fact about history and not about the data, so they are named
    one by one at the call site by a person who knows which is which.
    """
    result = Plan()
    remove = dict(remove or {})

    by_video: dict[str, list[Report]] = {}
    for report in reports:
        by_video.setdefault(report.video_id, []).append(report)

    # Names for every video that is keeping a file, resolved together, because whether a name
    # is contested is a property of the set and cannot be decided one row at a time.
    keepers = {
        video_id: sorted(group, key=lambda r: (rank(r.engine), r.engine))[0]
        for video_id, group in by_video.items()
        if video_id not in remove
    }
    buildable = {
        video_id: named
        for video_id, keep in keepers.items()
        if (named := file_name(keep.channel, keep.title, keep.published_at)) is not None
    }
    resolved, result.contested = flat_names(buildable)
    wanted_names = {
        video_id: Named(name=resolved[video_id], truncated=buildable[video_id].truncated)
        for video_id in buildable
    }

    for video_id, group in sorted(by_video.items()):
        ordered = sorted(group, key=lambda r: (rank(r.engine), r.engine))

        if video_id in remove:
            # Every copy goes, and none of them is renamed. A file on its way to the bin does
            # not need a better name first, and renaming it would only make the bin harder to
            # read if somebody came looking for what we removed.
            for doomed in ordered:
                if doomed.drive_file_id:
                    result.removals.append(
                        Removal(doomed.doc_id, video_id, doomed.engine,
                                doomed.drive_file_id, remove[video_id])
                    )
                else:
                    result.skipped.append(
                        Skipped(doomed.doc_id, video_id, doomed.engine,
                                "asked to be removed, but it was never in Drive")
                    )
            continue

        keep, rest = ordered[0], ordered[1:]

        for loser in rest:
            if loser.drive_file_id:
                result.removals.append(
                    Removal(
                        doc_id=loser.doc_id,
                        video_id=video_id,
                        engine=loser.engine,
                        drive_file_id=loser.drive_file_id,
                        reason=(
                            f"flattened to one file per video; {keep.engine} is kept for "
                            f"{video_id} and {loser.engine} is the second copy"
                        ),
                    )
                )
            else:
                result.skipped.append(
                    Skipped(loser.doc_id, video_id, loser.engine,
                            "second copy, but it was never in Drive — nothing to remove")
                )

        named = wanted_names.get(video_id)
        if named is None:
            missing = "publication date" if year(keep.published_at) is None else "channel or title"
            result.skipped.append(
                Skipped(keep.doc_id, video_id, keep.engine,
                        f"no name can be built: {missing} is missing")
            )
            continue

        if not keep.drive_file_id:
            result.skipped.append(
                Skipped(keep.doc_id, video_id, keep.engine,
                        f"never copied to Drive; the next sync uploads it as {named.name}")
            )
            continue

        result.renames.append(
            Rename(keep.doc_id, video_id, keep.drive_file_id, named.name, named.truncated)
        )

    seen: dict[str, list[str]] = {}
    for rename in result.renames:
        seen.setdefault(rename.new_name, []).append(rename.video_id)
    result.collisions = {name: ids for name, ids in seen.items() if len(ids) > 1}

    return result
