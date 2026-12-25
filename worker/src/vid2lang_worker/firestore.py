"""The Firestore client.

Built once, from the service-account key the config found. Nothing here reaches for
Application Default Credentials: the worker runs on a personal machine that may well have
other Google credentials lying around, and picking one up by accident would mean writing to
whichever project happened to be configured.
"""

from __future__ import annotations

import os
from functools import lru_cache

from google.cloud import firestore
from google.oauth2 import service_account

from .config import Config
from .log import get

log = get("firestore")


@lru_cache(maxsize=1)
def _cached_client(
    project_id: str, key_path: str, emulator: str | None, cloud: bool = False
) -> firestore.Client:
    if emulator:
        # The emulator mints its own credentials; a real key would be rejected.
        log.info("using the Firestore emulator at %s", emulator)
        return firestore.Client(project=project_id)
    if cloud:
        # The one place application default credentials are wanted: Cloud Run attaches the
        # worker's own service account, and there is no key file in the image to read. The
        # warning above is about a personal machine; this is not one.
        return firestore.Client(project=project_id)
    credentials = service_account.Credentials.from_service_account_file(key_path)
    return firestore.Client(project=project_id, credentials=credentials)


def client(config: Config) -> firestore.Client:
    """The Firestore client for this configuration.

    Honours ``FIRESTORE_EMULATOR_HOST`` so the same code path is testable locally.
    """
    emulator = os.environ.get("FIRESTORE_EMULATOR_HOST")
    _refuse_production_under_pytest(emulator)
    if not emulator and config.service_account is None and not config.cloud:
        raise RuntimeError(
            "no service-account key; set VID2LANG_SERVICE_ACCOUNT or run against the emulator"
        )
    return _cached_client(
        config.project_id,
        str(config.service_account) if config.service_account else "",
        emulator,
        config.cloud,
    )


def _refuse_production_under_pytest(emulator: str | None) -> None:
    """A test process may not hold a handle to the real project.

    The counterpart of the guard in ``functions/src/lib/firebase.ts``, and here for the same
    reason: ``config.service_account`` resolves ``~/.config/vid2lang/service-account.json`` on
    this machine whether or not anybody meant it to, so a test that reached this factory would
    get production Firestore with full credentials. No worker test does today — they all inject
    a fake — but "no test does today" is the state this guard exists to keep.

    ``PYTEST_VERSION`` is set for the whole session, import time included, and by nothing else.
    ``PYTEST_CURRENT_TEST`` is checked too so an older pytest is covered.
    """
    if emulator:
        return
    if not (os.environ.get("PYTEST_VERSION") or os.environ.get("PYTEST_CURRENT_TEST")):
        return
    raise RuntimeError(
        "refusing to hand a test process the real project: the Firestore client was built "
        "under pytest with no FIRESTORE_EMULATOR_HOST. Inject a fake database, or point the "
        "test at the emulator."
    )
