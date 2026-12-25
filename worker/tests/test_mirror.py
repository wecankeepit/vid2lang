

class TestSupersededFiles:
    """What happens to the old file when a report is renamed.

    Translating titles renamed three files at once. Without pruning, the mirror would hold
    both names with identical content — the archaeology this directory exists not to be.
    """

    def test_only_files_the_mirror_wrote_are_candidates(self, tmp_path) -> None:
        # The rule that makes writing into someone's directory safe: the manifest is the
        # record of what we wrote, and anything absent from it is never touched.
        import json

        from vid2lang_worker.mirror import MANIFEST, sync

        root = tmp_path
        (root / "Chan").mkdir()
        ours = root / "Chan" / "Old Name.gemini.md"
        theirs = root / "Chan" / "my own notes.md"
        ours.write_text("old", encoding="utf-8")
        theirs.write_text("mine", encoding="utf-8")
        (root / MANIFEST).write_text(
            json.dumps({"Chan/Old Name.gemini.md": "t1"}), encoding="utf-8"
        )

        class Doc:
            id = "v1"

            @staticmethod
            def to_dict() -> dict:
                return {
                    "engine": "gemini", "videoId": "v1", "storagePath": "p",
                    "channel": "Chan", "title": "New Name", "generatedAt": "t2",
                }

        class DB:
            @staticmethod
            def collection(_name: str):
                class C:
                    @staticmethod
                    def stream():
                        return [Doc()]
                return C()

        class Storage:
            @staticmethod
            def read_text(_path: str) -> str:
                return "new"

        result = sync(DB(), Storage(), root)
        assert (root / "Chan" / "New Name.gemini.md").is_file()
        assert not ours.exists(), "the renamed file we wrote should go"
        assert theirs.exists(), "a file we never wrote must be left alone"
        assert result.removed == 1


class TestCollidingNames:
    """Two reports that want the same filename.

    Found in production: two uploads both titled `upload_test` resolved to one path. The
    mirror wrote it on every single pass — each sync saw the manifest holding the other
    report's timestamp — and one of the two was never on disk at all.
    """

    def entries(self):
        from vid2lang_worker.mirror import Entry

        return [
            Entry("a_gemini", "Uploads", "upload_test", "up_a", "gemini"),
            Entry("b_gemini", "Uploads", "upload_test", "up_b", "gemini"),
            Entry("c_gemini", "Uploads", "something else", "up_c", "gemini"),
        ]

    def test_both_claimants_take_the_longer_name(self):
        from vid2lang_worker.mirror import resolve_paths

        names = resolve_paths(self.entries())
        assert names["a_gemini"] == "Uploads/upload_test.up_a.gemini.md"
        assert names["b_gemini"] == "Uploads/upload_test.up_b.gemini.md"
        # Nobody keeps the bare name: which one kept it would otherwise depend on iteration
        # order, and the file would imply it was the only report of that title.
        assert "Uploads/upload_test.gemini.md" not in names.values()

    def test_an_uncontested_name_is_left_short(self):
        from vid2lang_worker.mirror import resolve_paths

        names = resolve_paths(self.entries())
        assert names["c_gemini"] == "Uploads/something else.gemini.md"

    def test_the_same_title_under_two_engines_does_not_collide(self):
        from vid2lang_worker.mirror import Entry, resolve_paths

        names = resolve_paths(
            [
                Entry("x_gemini", "C", "One Talk", "vid1", "gemini"),
                Entry("x_twelvelabs", "C", "One Talk", "vid1", "twelvelabs"),
            ]
        )
        # The engine is already in the filename, so these were never in contention.
        assert names["x_gemini"] == "C/One Talk.gemini.md"
        assert names["x_twelvelabs"] == "C/One Talk.twelvelabs.md"

    def test_a_titleless_report_already_named_by_its_id_is_not_doubled(self):
        from vid2lang_worker.mirror import Entry, resolve_paths

        names = resolve_paths(
            [
                Entry("p", "C", "", "vid1", "gemini"),
                Entry("q", "C", "", "vid1", "gemini"),
            ]
        )
        # The stem is already the video id, so appending it again would read `vid1.vid1`.
        assert set(names.values()) == {"C/vid1.gemini.md"}
