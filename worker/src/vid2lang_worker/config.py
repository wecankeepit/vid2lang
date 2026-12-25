"""Worker configuration.

Nothing here reads from the repository. Secrets live in ``~/.config/vid2lang/secrets.env``
(mode 700) and the service-account key beside it; both are outside the tree on purpose, and
every value can be overridden by an environment variable for a launchd or Task Scheduler
plist that would rather be explicit.
"""

from __future__ import annotations

import os
import platform
from dataclasses import dataclass, field
from pathlib import Path

from .log import get

log = get("config")

DEFAULT_CONFIG_DIR = Path.home() / ".config" / "vid2lang"
DEFAULT_SECRETS_FILE = DEFAULT_CONFIG_DIR / "secrets.env"
DEFAULT_SERVICE_ACCOUNT = DEFAULT_CONFIG_DIR / "service-account.json"
DEFAULT_REPORT_MIRROR = Path.home() / "vid2lang" / "reports"

PROJECT_ID = "your-project-id"

#: The `runner` value of tasks meant for the cloud worker (`docs/MULTI-USER.md` §3.4).
RUNNER_CLOUD = "cloud"


def load_env_file(path: Path) -> dict[str, str]:
    """Read a ``KEY=value`` file. Blank lines and ``#`` comments are skipped.

    Values are taken literally apart from one layer of surrounding quotes; no shell
    expansion, because a config file that runs code is a config file that surprises you.
    """
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


@dataclass(frozen=True)
class Config:
    project_id: str
    config_dir: Path
    secrets_file: Path
    service_account: Path | None
    report_mirror: Path
    worker_id: str
    poll_interval_seconds: float
    heartbeat_seconds: float
    twelvelabs_api_key: str | None = field(repr=False, default=None)
    gemini_api_key: str | None = field(repr=False, default=None)
    #: The project's own API key, for `vid2lang api`. Read from the same secrets file as
    #: everything else so there is one convention for where credentials live.
    api_key: str | None = field(repr=False, default=None)
    api_base_url: str = "https://your-project-id.web.app/api/v1"
    #: Browser to read YouTube cookies from, for age-gated videos Arm A-prime must fetch.
    #: Opt-in: reading a browser's cookie jar is not something to do unasked.
    cookies_from_browser: str | None = None
    #: Which machine this daemon is, for the task `runner` field (multi-user stage 1). Absent
    #: means this is the original Mac mini: it takes tasks that name no runner and nothing
    #: else. A daemon on another machine sets `VID2LANG_MACHINE_ID` and takes tasks that name
    #: no runner plus those aimed at `local:<its id>`. Nothing writes `runner` yet.
    machine_id: str | None = None
    #: This process is the cloud worker (Cloud Run), not a machine of anyone's. It takes tasks
    #: whose `runner` is `cloud` and **nothing else**, answers AI asks only through the user's
    #: own OpenRouter connection, and holds no AI key of its own: `load` drops them, whatever
    #: the environment says. Its credentials are the service account Cloud Run attaches
    #: (application default credentials), never a key file.
    cloud: bool = False
    #: How many tasks one cloud process runs at once. The mini reads its own from the owner's
    #: settings; a Cloud Run instance's memory is fixed, so this is a deployment fact.
    cloud_concurrency: int = 1

    @property
    def runner(self) -> str | None:
        """The `runner` value that names this daemon, or None for the original mini."""
        if self.cloud:
            return RUNNER_CLOUD
        return f"local:{self.machine_id}" if self.machine_id else None

    @property
    def problems(self) -> list[str]:
        """What stands between this configuration and a worker that can do anything."""
        found: list[str] = []
        if self.cloud:
            # Nothing a mini needs is wanted here: no key file, no secrets file, no AI keys.
            return found
        if self.service_account is None:
            found.append(
                f"no service-account key (looked for {self.config_dir / 'service-account.json'}; "
                "override with VID2LANG_SERVICE_ACCOUNT or GOOGLE_APPLICATION_CREDENTIALS)"
            )
        if not self.secrets_file.is_file():
            found.append(f"no secrets file at {self.secrets_file}")
        if not self.twelvelabs_api_key:
            found.append("TWELVELABS_API_KEY is unset, so Arm B tasks cannot run")
        if not self.gemini_api_key:
            found.append("GEMINI_API_KEY is unset, so Arm A-prime tasks cannot run")
        return found

    @property
    def can_claim_tasks(self) -> bool:
        """Firestore credentials are the floor; without them there is no queue to read.

        The cloud worker's are the ones its platform attaches, so it needs no file.
        """
        return self.cloud or self.service_account is not None


def _mirror_root(merged: dict[str, str]) -> Path:
    """Where the human-readable mirror goes, with the emulator kept out of the real one.

    A worker pointed at an emulator has a *different* `reports` collection — usually one
    fixture document — and the mirror's manifest is a complete statement of what it wrote. So
    an emulator worker that mirrors into the real directory replaces a 228-entry manifest with
    a one-entry one, and the next real sweep rewrites all 228 files and removes the fixture as
    an orphan. That ran for three months before anyone read the counts.

    An explicit `VID2LANG_REPORT_MIRROR` is always honoured: someone who names a path means
    it. It is only the *default* that moves aside, and loudly, because silently mirroring
    somewhere other than where the operator expects is its own trap.
    """
    explicit = merged.get("VID2LANG_REPORT_MIRROR")
    if explicit:
        return Path(explicit).expanduser()
    if merged.get("FIRESTORE_EMULATOR_HOST") or os.environ.get("FIRESTORE_EMULATOR_HOST"):
        redirected = DEFAULT_REPORT_MIRROR.with_name(DEFAULT_REPORT_MIRROR.name + "-emulator")
        log.warning(
            "FIRESTORE_EMULATOR_HOST is set, so the report mirror goes to %s instead of %s; "
            "set VID2LANG_REPORT_MIRROR to override",
            redirected,
            DEFAULT_REPORT_MIRROR,
        )
        return redirected
    return DEFAULT_REPORT_MIRROR


def _first_existing(*candidates: str | None) -> Path | None:
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate).expanduser()
        if path.is_file():
            return path
    return None


def load(config_dir: Path | None = None, runner: str | None = None) -> Config:
    """Assemble the configuration from the secrets file and the environment.

    Environment wins: a value already exported is never overwritten by the file, so a
    service manager can pin something without editing shared config.

    `runner` is `--runner` on the command line, else `VID2LANG_RUNNER`: `cloud` makes this the
    cloud worker, anything else (or nothing) is the machine daemon it has always been.
    """
    directory = Path(
        config_dir or os.environ.get("VID2LANG_CONFIG_DIR") or DEFAULT_CONFIG_DIR
    ).expanduser()
    secrets_file = Path(
        os.environ.get("VID2LANG_SECRETS") or directory / "secrets.env"
    ).expanduser()

    file_values = load_env_file(secrets_file)
    merged = {**file_values, **os.environ}
    chosen = (runner or merged.get("VID2LANG_RUNNER") or "local").strip().lower()
    if chosen not in ("local", RUNNER_CLOUD):
        raise ValueError(f"runner takes local or cloud, not {chosen!r}")
    cloud = chosen == RUNNER_CLOUD
    if cloud and (merged.get("VID2LANG_MACHINE_ID") or "").strip():
        # A cloud instance is nobody's machine. Both set would mean a task could be aimed at
        # `local:<id>` and claimed by something that has no home.
        raise ValueError("the cloud runner has no machine id: unset VID2LANG_MACHINE_ID")

    def secret(name: str) -> str | None:
        """An API key, preferring the project's own secrets file over the ambient shell.

        The opposite of every other value here, and deliberately. This machine has a personal
        GEMINI_API_KEY exported in the shell that belongs to a different billing account, and
        the ordinary precedence would quietly spend that account's money on this project's
        runs — a bug whose only symptom is a bill in the wrong place. A launchd plist that
        genuinely wants to override a key can still say so with VID2LANG_<NAME>.
        """
        return os.environ.get(f"VID2LANG_{name}") or file_values.get(name) or os.environ.get(name)

    # The cloud worker never finds a key file, even a stray one: its identity is the service
    # account Cloud Run attaches, so a bug that read a file would be reading someone's key.
    service_account = None if cloud else _first_existing(
        merged.get("VID2LANG_SERVICE_ACCOUNT"),
        merged.get("GOOGLE_APPLICATION_CREDENTIALS"),
        str(directory / "service-account.json"),
    )

    return Config(
        project_id=merged.get("VID2LANG_PROJECT_ID", PROJECT_ID),
        config_dir=directory,
        secrets_file=secrets_file,
        service_account=service_account,
        report_mirror=_mirror_root(merged),
        worker_id=merged.get("VID2LANG_WORKER_ID") or f"{platform.node()}-{os.getpid()}",
        poll_interval_seconds=float(merged.get("VID2LANG_POLL_SECONDS", "5")),
        heartbeat_seconds=float(merged.get("VID2LANG_HEARTBEAT_SECONDS", "30")),
        twelvelabs_api_key=None if cloud else secret("TWELVELABS_API_KEY"),
        gemini_api_key=None if cloud else secret("GEMINI_API_KEY"),
        api_key=secret("VID2LANG_API_KEY"),
        api_base_url=secret("VID2LANG_API_BASE_URL") or "https://your-project-id.web.app/api/v1",
        cookies_from_browser=merged.get("VID2LANG_COOKIES_FROM_BROWSER") or None,
        machine_id=(merged.get("VID2LANG_MACHINE_ID") or "").strip() or None,
        cloud=cloud,
        cloud_concurrency=max(1, int(merged.get("VID2LANG_CONCURRENCY") or 1)),
    )
