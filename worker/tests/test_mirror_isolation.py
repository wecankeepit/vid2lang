"""The mirror must never carry an emulator's reports into the operator's real directory.

This is a regression test for a three-month bug whose only visible symptom was a log line
naming a video nobody recognised. A Functions test spawned the worker with
`FIRESTORE_EMULATOR_HOST` set and nothing else, so the worker read the emulator's single
fixture report, mirrored it into the real `~/vid2lang/reports`, and — because the manifest is
a *complete* statement of what the mirror wrote — replaced a 228-entry manifest with a
one-entry one. Every subsequent real sweep then reported `228 written, 0 unchanged,
1 superseded`: all 228 files rewritten, and the fixture removed as an orphan.

The numbers were in the daemon log the whole time. What hid it was reading the removal line
and not the counts beside it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from vid2lang_worker import config as config_module
from vid2lang_worker import mirror


class FakeDB:
    def collection(self, _name: str):  # noqa: ANN201
        class Empty:
            def stream(self):  # noqa: ANN201
                return iter(())

        return Empty()


class FakeStorage:
    def read_text(self, _path: str) -> str:
        return "# nothing"


class TestTheConfigDefaultMovesAside:
    def test_an_emulator_does_not_resolve_to_the_real_mirror(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FIRESTORE_EMULATOR_HOST", "127.0.0.1:8080")
        monkeypatch.delenv("VID2LANG_REPORT_MIRROR", raising=False)
        resolved = config_module._mirror_root({})
        assert resolved != config_module.DEFAULT_REPORT_MIRROR
        assert resolved.name.endswith("-emulator")

    def test_without_an_emulator_the_default_is_the_real_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The control. Without it the test above would pass against a function that always
        # redirected, which would quietly stop the real mirror from ever updating.
        monkeypatch.delenv("FIRESTORE_EMULATOR_HOST", raising=False)
        monkeypatch.delenv("VID2LANG_REPORT_MIRROR", raising=False)
        assert config_module._mirror_root({}) == config_module.DEFAULT_REPORT_MIRROR

    def test_an_explicit_path_wins_over_both(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FIRESTORE_EMULATOR_HOST", "127.0.0.1:8080")
        chosen = config_module._mirror_root({"VID2LANG_REPORT_MIRROR": "/tmp/named-by-hand"})
        assert chosen == Path("/tmp/named-by-hand"), "someone who names a path means it"


class TestSyncRefusesTheRealMirror:
    def test_an_emulator_sync_into_the_real_mirror_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FIRESTORE_EMULATOR_HOST", "127.0.0.1:8080")
        with pytest.raises(RuntimeError, match="refusing to mirror an emulator"):
            mirror.sync(FakeDB(), FakeStorage(), config_module.DEFAULT_REPORT_MIRROR)

    def test_it_raises_rather_than_skipping(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A silent skip would leave a mirror that quietly stops updating — the same class of
        # bug one layer along — so the refusal has to be loud.
        monkeypatch.setenv("FIRESTORE_EMULATOR_HOST", "127.0.0.1:8080")
        with pytest.raises(RuntimeError):
            mirror.sync(FakeDB(), FakeStorage(), config_module.DEFAULT_REPORT_MIRROR)

    def test_a_throwaway_root_is_fine_under_an_emulator(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The guard must stop one path, not emulator mirroring altogether: the spawned worker
        # in the Functions suite is *supposed* to mirror, just not there.
        monkeypatch.setenv("FIRESTORE_EMULATOR_HOST", "127.0.0.1:8080")
        assert mirror.sync(FakeDB(), FakeStorage(), tmp_path).written == 0

    def test_the_real_root_is_fine_without_an_emulator(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # The other control: the guard keys on the emulator, not on the path alone. Pointed at
        # a path that only *looks* like the default, with no emulator set, it must not fire.
        monkeypatch.delenv("FIRESTORE_EMULATOR_HOST", raising=False)
        monkeypatch.setattr(config_module, "DEFAULT_REPORT_MIRROR", tmp_path)
        assert mirror.sync(FakeDB(), FakeStorage(), tmp_path).written == 0


def test_no_test_in_this_suite_can_reach_the_operators_mirror() -> None:
    """The real directory must not be touched by a test run, whatever else changes here.

    Asserted on the rule rather than on the directory: checking an mtime would pass on a
    machine where the mirror does not exist yet, which is exactly where a new contributor
    runs the suite.
    """
    source = Path(mirror.__file__).read_text(encoding="utf-8")
    assert "_refuse_emulator_in_the_real_mirror(root)" in source, (
        "sync must call the guard before it reads or writes a manifest"
    )
    guard = source[source.index("def _refuse_emulator_in_the_real_mirror") :]
    assert "FIRESTORE_EMULATOR_HOST" in guard
    assert "raise RuntimeError" in guard


class FakeDBWith:
    """A reports collection with whatever rows the test names."""

    def __init__(self, docs: list[tuple[str, dict]]) -> None:
        self.docs = docs

    def collection(self, _name: str):  # noqa: ANN201
        docs = self.docs

        class Coll:
            def stream(self):  # noqa: ANN201
                class Doc:
                    def __init__(self, i: str, d: dict) -> None:
                        self.id = i
                        self._d = d

                    def to_dict(self) -> dict:
                        return self._d

                return iter([Doc(i, d) for i, d in docs])

        return Coll()


ONE_REPORT = [
    (
        "r1",
        {
            "engine": "gemini",
            "videoId": "vid1",
            "latestStoragePath": "reports/vid1/gemini/latest.md",
            "channel": "chan",
            "title": "A talk",
            "generatedAt": "2026-12-15",
        },
    )
]


class TestAnEmptyReadIsNotADeletion:
    """A read that returns nothing must not be mistaken for every report being deleted.

    The removal loop deletes every manifest entry no current report claims, so an empty read
    does not merely save an empty manifest — it **deletes every mirrored file first**, then
    the next sweep rewrites all of them. The daemon logged exactly that on 2026-12-15 at
    11:01:44: `228 written, 0 unchanged, 0 failed`, with no orphan beside it.
    """

    def _populated(self, tmp_path: Path) -> Path:
        mirror.sync(FakeDBWith(ONE_REPORT), FakeStorage(), tmp_path)
        written = tmp_path / "chan" / "A talk.gemini.md"
        assert written.is_file(), "the control: the mirror really did write a file"
        return written

    def test_the_file_survives_an_empty_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("FIRESTORE_EMULATOR_HOST", raising=False)
        written = self._populated(tmp_path)
        mirror.sync(FakeDB(), FakeStorage(), tmp_path)
        assert written.is_file(), "an empty read deleted a mirrored report"

    def test_the_manifest_survives_an_empty_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("FIRESTORE_EMULATOR_HOST", raising=False)
        self._populated(tmp_path)
        before = (tmp_path / mirror.MANIFEST).read_text(encoding="utf-8")
        mirror.sync(FakeDB(), FakeStorage(), tmp_path)
        assert (tmp_path / mirror.MANIFEST).read_text(encoding="utf-8") == before

    def test_it_is_counted_as_a_failure_so_the_daemon_logs_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The daemon only logs a sweep when written or failed is non-zero. A silent refusal
        # would leave a mirror that quietly stops updating with nothing in the log — the same
        # trap as the guard above, so this asserts the noise, not just the restraint.
        monkeypatch.delenv("FIRESTORE_EMULATOR_HOST", raising=False)
        self._populated(tmp_path)
        assert mirror.sync(FakeDB(), FakeStorage(), tmp_path).failed == 1

    def test_an_empty_read_against_an_empty_mirror_is_still_fine(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The control on the other side: a first run with nothing to mirror must not be
        # treated as a failure, or every fresh checkout reports one.
        monkeypatch.delenv("FIRESTORE_EMULATOR_HOST", raising=False)
        assert mirror.sync(FakeDB(), FakeStorage(), tmp_path).failed == 0

    def test_a_genuine_single_deletion_still_removes_its_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The guard must not stop real removals: it keys on *everything* vanishing at once,
        # not on anything vanishing. Two reports down to one still cleans up the one that went.
        monkeypatch.delenv("FIRESTORE_EMULATOR_HOST", raising=False)
        two = [*ONE_REPORT, ("r2", {**ONE_REPORT[0][1], "videoId": "vid2", "title": "Another"})]
        mirror.sync(FakeDBWith(two), FakeStorage(), tmp_path)
        gone = tmp_path / "chan" / "Another.gemini.md"
        assert gone.is_file()
        mirror.sync(FakeDBWith(ONE_REPORT), FakeStorage(), tmp_path)
        assert not gone.is_file(), "a real deletion must still be honoured"
        assert (tmp_path / "chan" / "A talk.gemini.md").is_file()
