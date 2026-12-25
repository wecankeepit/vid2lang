"""A user's stored connection key, opened for one task and then let go.

`docs/MULTI-USER.md` §3.1 and worker2's `packages/shared/src/connectionKeys.ts`
(`docs/CONNECTION-KEYS.md`). The key a user connects (their OpenRouter key) is stored by
Functions, envelope-encrypted, at `users/{uid}/connectionKeys/{name}`:

    { v: 1, alg: 'AES-256-GCM', wrappedKey: b64, iv: b64, ciphertext: b64,
      kmsKeyVersion, createdAt }

* a random 32-byte data key encrypts the secret; `ciphertext` is the AES-256-GCM output **with
  the 16-byte tag last**, which is the shape `AESGCM.decrypt` takes directly;
* Cloud KMS (`openrouter-keys`) wrapped the data key; `wrappedKey` is KMS's own `ciphertext`;
* the associated data, at **both** layers, is the UTF-8 bytes of
  `vid2lang/connection/{uid}/{name}`, so a document copied under another user or another
  connection name opens to nothing.

Unwrapping is one KMS `:decrypt` call over REST with the worker's own credentials, so the worker
gains no dependency beyond `google-auth`, which it already has, and `cryptography`.

**What this module will not do is let the plain key leave.** It is returned as a `Secret`,
whose `repr`, `str` and pickling show nothing, so it cannot land in a log line, an exception
message, a Firestore document or a task document by being formatted. Reading it takes the
explicit `.reveal()`, and `router_openrouter` is the one caller that does, to build an
`Authorization` header. The data key is a `bytearray` overwritten with zeros once it has done
its work. Nothing is cached: each task opens the key again, and a key rotated or revoked takes
effect on the next task.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .log import get

log = get("connection_keys")

KMS_KEY = (
    "projects/vid2lang/locations/us-central1/keyRings/vid2lang-connections/"
    "cryptoKeys/openrouter-keys"
)
KMS_DECRYPT_URL = f"https://cloudkms.googleapis.com/v1/{KMS_KEY}:decrypt"
ENVELOPE_VERSION = 1
ENVELOPE_ALG = "AES-256-GCM"
KMS_SCOPE = "https://www.googleapis.com/auth/cloud-platform"


class ConnectionKeyError(RuntimeError):
    """Why a key could not be opened, in words that never contain the key or its envelope."""


class Secret:
    """A string that will not print itself. `.reveal()` is the only way to the value."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        object.__setattr__(self, "_value", value)

    def reveal(self) -> str:
        return self._value  # type: ignore[no-any-return]

    def __repr__(self) -> str:
        return "Secret(***)"

    __str__ = __repr__

    def __format__(self, spec: str) -> str:
        return "Secret(***)"

    def __reduce__(self) -> Any:
        raise TypeError("a Secret is not serialised")

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("a Secret is immutable")

    def __bool__(self) -> bool:
        return bool(self._value)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Secret) and other._value == self._value

    def __hash__(self) -> int:
        return hash(("Secret", self._value))


def associated_data(uid: str, name: str) -> bytes:
    """The bytes both layers authenticate: `vid2lang/connection/{uid}/{name}`, UTF-8."""
    return f"vid2lang/connection/{uid}/{name}".encode()


def _b64(value: Any, field: str) -> bytes:
    if not isinstance(value, str) or not value:
        raise ConnectionKeyError(f"the stored key has no {field}")
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as error:
        raise ConnectionKeyError(f"the stored key's {field} is not base64") from error


#: `(wrapped_key, associated_data) -> data_key`. Injected in tests; production calls KMS.
Unwrap = Callable[[bytes, bytes], bytes]


def kms_unwrap_for(config: Any) -> Unwrap:
    """An unwrap function that calls Cloud KMS as this worker's own service account."""

    def unwrap(wrapped: bytes, aad: bytes) -> bytes:
        import google.auth  # noqa: PLC0415
        from google.auth.transport.requests import AuthorizedSession  # noqa: PLC0415
        from google.oauth2 import service_account  # noqa: PLC0415

        account = getattr(config, "service_account", None)
        if account is not None and account.exists():
            credentials = service_account.Credentials.from_service_account_file(
                str(account), scopes=[KMS_SCOPE]
            )
        else:
            credentials, _project = google.auth.default(scopes=[KMS_SCOPE])
        response = AuthorizedSession(credentials).post(
            KMS_DECRYPT_URL,
            json={
                "ciphertext": base64.b64encode(wrapped).decode(),
                "additionalAuthenticatedData": base64.b64encode(aad).decode(),
            },
            timeout=30,
        )
        if response.status_code != 200:
            # The body can echo request fields; the status and KMS's own error word are enough.
            raise ConnectionKeyError(
                f"Cloud KMS would not unwrap the key (HTTP {response.status_code})"
            )
        try:
            return base64.b64decode(response.json()["plaintext"], validate=True)
        except (KeyError, ValueError, binascii.Error) as error:
            raise ConnectionKeyError("Cloud KMS answered without a usable plaintext") from error

    return unwrap


def open_envelope(envelope: dict[str, Any], uid: str, name: str, unwrap: Unwrap) -> Secret:
    """The secret inside one stored envelope, or a `ConnectionKeyError` that says why."""
    from cryptography.exceptions import InvalidTag  # noqa: PLC0415
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: PLC0415

    if envelope.get("v") != ENVELOPE_VERSION:
        raise ConnectionKeyError(f"the stored key is version {envelope.get('v')!r}, not 1")
    if envelope.get("alg") != ENVELOPE_ALG:
        raise ConnectionKeyError(f"the stored key uses {envelope.get('alg')!r}, not {ENVELOPE_ALG}")
    wrapped = _b64(envelope.get("wrappedKey"), "wrappedKey")
    iv = _b64(envelope.get("iv"), "iv")
    sealed = _b64(envelope.get("ciphertext"), "ciphertext")
    if len(iv) != 12:
        raise ConnectionKeyError("the stored key's iv is not 12 bytes")
    aad = associated_data(uid, name)

    data_key = bytearray(unwrap(wrapped, aad))
    try:
        if len(data_key) != 32:
            raise ConnectionKeyError("the unwrapped data key is not 32 bytes")
        try:
            plain = AESGCM(bytes(data_key)).decrypt(iv, sealed, aad)
        except InvalidTag:
            # `from None`: the chained error carries nothing worth keeping, and nothing here
            # should be able to carry the envelope into a traceback.
            raise ConnectionKeyError(
                "the stored key does not open for this user and connection"
            ) from None
        try:
            return Secret(plain.decode("utf-8"))
        except UnicodeDecodeError as error:
            raise ConnectionKeyError("the stored key is not text") from error
    finally:
        for i in range(len(data_key)):
            data_key[i] = 0


def load_connection_key(db: Any, uid: str, name: str, unwrap: Unwrap) -> Secret | None:
    """The user's key for one connection, or None when none is stored.

    Reads `users/{uid}/connectionKeys/{name}` and opens it. Per call, never cached. A document
    that exists but cannot be opened raises, because "no key" and "a key we cannot read" are
    different problems and the second one deserves to be seen.
    """
    snapshot = db.document(f"users/{uid}/connectionKeys/{name}").get()
    if not snapshot.exists:
        return None
    return open_envelope(snapshot.to_dict() or {}, uid, name, unwrap)


def key_is_stored(db: Any, uid: str, name: str = "openrouter") -> bool:
    """Whether the user has a key envelope for this connection, without opening it.

    One document read: no KMS call, no secret. For deciding BEFORE any work whether a task can
    be answered at all, so a user who never connected is told so and nothing is downloaded. A
    read that fails answers True: not knowing is not a reason to refuse, and the ask itself will
    say what is wrong.
    """
    try:
        return bool(db.document(f"users/{uid}/connectionKeys/{name}").get().exists)
    except Exception as error:  # noqa: BLE001 - see above
        log.warning("could not check for the %s key of %s: %s", name, uid, error)
        return True


@dataclass(frozen=True)
class KeyAccess:
    """How a router gets a user's key when it needs it: lazily, and not before."""

    db: Any
    uid: str
    unwrap: Unwrap
    name: str = "openrouter"

    def __call__(self) -> Secret | None:
        return load_connection_key(self.db, self.uid, self.name, self.unwrap)
