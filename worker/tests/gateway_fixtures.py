"""Fixtures shared by more than one test module.

**Imported as a bare module, not as `tests.gateway_fixtures`.** `worker/tests` has no
`__init__.py`, so pytest's prepend import mode puts the test file's own directory on
`sys.path` -- which makes `from gateway_fixtures import ...` resolve wherever pytest is
started from. `from tests.X import ...` only resolves when the working directory is `worker/`,
and the documented script (`pnpm test:worker`) runs from the repo root, where it fails with
`ModuleNotFoundError: No module named 'tests'`. Seven tests passed from `worker/` and failed
from the root for exactly that reason: a check is only real where it actually runs.
"""

from __future__ import annotations

import json
from typing import Any

SHOTS = json.dumps(
    {"shots": [{"start": 1.0, "end": 4.0, "visible": "a desk", "on_screen_text": []}]}
)


class FakeGateway:
    """A gateway whose ask raises, or returns a job."""

    def __init__(self, *, raises: BaseException | None = None, job: Any = None) -> None:
        self.raises = raises
        self.job = job
        self.asks = 0
        self.reads = 0

    def ask(self, **kw: Any) -> Any:
        self.asks += 1
        if self.raises is not None:
            raise self.raises
        return self.job

    def read(self, video_id: str, wait_seconds: int = 0) -> Any:
        """**`wait_seconds`, matching `BloomwinnowVideo.read`.**

        This said `wait` until it was moved here, which is the stub signature that cost a live
        run: `gemini_file` called `read(wait=...)`, the fake accepted it, every test passed,
        and proof job 1 died on `unexpected keyword argument 'wait'` in production. The other
        fake was corrected in 7562bdd; this one was still wrong. A fake that matches the
        caller rather than the class proves only that the caller agrees with itself.
        """
        self.reads += 1
        return self.job
