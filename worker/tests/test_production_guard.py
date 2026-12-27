"""A test process may not hold a handle to the real project.

The counterpart of ``functions/test/productionGuard.test.ts``. The Functions side had the
incident — on 2026-12-15 a direct ``tsx --test`` run wrote ``bloomwinnowAsks/2026-12-15`` into
production — and the worker has the same shape of hole: ``config.service_account`` resolves
``~/.config/vid2lang/service-account.json`` whether or not anybody meant it to, so a test that
reached the Firestore factory would get production with full credentials.

No worker test reaches it today. "No test does today" is what these assertions keep true.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from vid2lang_worker import firestore as fs


@dataclass
class Cfg:
    project_id: str = "vid2lang"
    service_account: Path | None = Path("/Users/nobody/.config/vid2lang/service-account.json")


class TestTheGuard:
    def test_a_test_without_an_emulator_cannot_build_a_client(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("FIRESTORE_EMULATOR_HOST", raising=False)
        # PYTEST_VERSION is already set: this *is* a pytest session, which is the point.
        with pytest.raises(RuntimeError, match="refusing to hand a test process"):
            fs.client(Cfg())

    def test_it_refuses_before_it_reads_the_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The order matters: the service-account path above does not exist, so if the guard
        ran second the error would be about the key and the real complaint would be lost."""
        monkeypatch.delenv("FIRESTORE_EMULATOR_HOST", raising=False)
        with pytest.raises(RuntimeError) as caught:
            fs.client(Cfg(service_account=None))
        assert "refusing to hand a test process" in str(caught.value)
        assert "service-account" not in str(caught.value)

    def test_an_emulator_is_allowed_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The control. Without it, a guard that always raised would pass the two above."""
        monkeypatch.setenv("FIRESTORE_EMULATOR_HOST", "127.0.0.1:8080")
        fs._refuse_production_under_pytest("127.0.0.1:8080")  # must not raise

    def test_outside_pytest_nothing_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The other control, and the one that matters: the daemon runs this factory for real.
        A guard that fired outside a test would stop the worker from starting."""
        monkeypatch.delenv("PYTEST_VERSION", raising=False)
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        fs._refuse_production_under_pytest(None)  # must not raise

    def test_either_marker_is_enough(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An older pytest sets only PYTEST_CURRENT_TEST; a newer one sets both. Either is a
        test process, so either refuses."""
        for marker in ("PYTEST_VERSION", "PYTEST_CURRENT_TEST"):
            monkeypatch.delenv("PYTEST_VERSION", raising=False)
            monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
            monkeypatch.setenv(marker, "whatever")
            with pytest.raises(RuntimeError, match="refusing to hand a test process"):
                fs._refuse_production_under_pytest(None)

    def test_the_guard_is_wired_into_the_factory(self) -> None:
        """Not just defined. A helper nothing calls is a comment."""
        source = Path(fs.__file__).read_text(encoding="utf-8")
        body = source[source.index("def client(") : source.index("def _refuse_production")]
        assert "_refuse_production_under_pytest(emulator)" in body
