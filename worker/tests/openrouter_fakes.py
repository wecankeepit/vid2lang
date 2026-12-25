"""Stand-ins for the world OpenRouter's backend talks to: Firestore and the network.

Nothing here calls a real service. `Net` replaces `urllib.request.urlopen` and answers by URL;
`FakeDb` is the slice of Firestore the spend ledger and the key loader touch.
"""

from __future__ import annotations

import base64
import io
import json
import os
import urllib.error
from dataclasses import dataclass, field
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from google.api_core import exceptions as gcloud_exceptions

from vid2lang_worker import connection_keys as ck

SECRET = "sk-or-v1-0123456789abcdef-TOPSECRET"


@dataclass
class Sent:
    method: str
    url: str
    headers: dict[str, str]
    body: bytes | None

    def json(self) -> Any:
        return json.loads(self.body.decode()) if self.body else None


class _Response(io.BytesIO):
    def __init__(self, status: int, payload: bytes) -> None:
        super().__init__(payload)
        self.status = status

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


@dataclass
class Net:
    """Routes a request to a canned reply by `(METHOD, url prefix)`; records everything sent.

    A reply is `(status, body)` where body is JSON-able or bytes; a list is served in order and
    its last item repeats, which is how a `/generation` that lags is written.
    """

    routes: dict[tuple[str, str], Any] = field(default_factory=dict)
    sent: list[Sent] = field(default_factory=list)

    def on(self, method: str, prefix: str, *replies: tuple[int, Any]) -> Net:
        self.routes[(method, prefix)] = list(replies)
        return self

    def __call__(self, request: Any, timeout: float | None = None) -> _Response:
        url = request.full_url
        sent = Sent(
            request.get_method(),
            url,
            {k.lower(): v for k, v in request.header_items()},
            request.data,
        )
        self.sent.append(sent)
        for (method, prefix), replies in self.routes.items():
            if method == sent.method and url.startswith(prefix):
                status, body = replies.pop(0) if len(replies) > 1 else replies[0]
                payload = body if isinstance(body, bytes) else json.dumps(body).encode()
                if status >= 400:
                    raise urllib.error.HTTPError(url, status, "err", {}, io.BytesIO(payload))  # type: ignore[arg-type]
                return _Response(status, payload)
        raise AssertionError(f"unexpected request: {sent.method} {url}")

    def to(self, prefix: str) -> list[Sent]:
        return [s for s in self.sent if s.url.startswith(prefix)]


class FakeSnapshot:
    def __init__(self, id: str, data: dict[str, Any] | None) -> None:  # noqa: A002
        self.id = id
        self._data = data

    @property
    def exists(self) -> bool:
        return self._data is not None

    def to_dict(self) -> dict[str, Any] | None:
        return dict(self._data) if self._data is not None else None


class FakeDoc:
    def __init__(self, store: dict[str, dict[str, Any]], id: str) -> None:  # noqa: A002
        self._store, self.id = store, id

    def get(self, **_: Any) -> FakeSnapshot:
        return FakeSnapshot(self.id, self._store.get(self.id))

    def create(self, data: dict[str, Any]) -> None:
        if self.id in self._store:
            raise gcloud_exceptions.AlreadyExists("exists")
        self._store[self.id] = {
            k: ("<server timestamp>" if type(v).__name__ == "Sentinel" else v)
            for k, v in data.items()
        }

    def set(self, data: dict[str, Any]) -> None:
        self._store[self.id] = dict(data)


class FakeCollection:
    def __init__(
        self, store: dict[str, dict[str, Any]], filters: list[tuple[str, Any]] | None = None
    ) -> None:
        self._store, self._filters = store, filters or []

    def document(self, id: str) -> FakeDoc:  # noqa: A002
        return FakeDoc(self._store, id)

    def where(self, filter: Any = None, **_: Any) -> FakeCollection:  # noqa: A002
        return FakeCollection(self._store, [*self._filters, (filter.field_path, filter.value)])

    def stream(self) -> list[FakeSnapshot]:
        return [
            FakeSnapshot(i, d)
            for i, d in self._store.items()
            if all(d.get(f) == v for f, v in self._filters)
        ]


class FakeDb:
    """`db.collection('users/u1/spend')` and `db.document('users/u1/connectionKeys/x')`."""

    def __init__(self) -> None:
        self.stores: dict[str, dict[str, dict[str, Any]]] = {}

    def store(self, path: str) -> dict[str, dict[str, Any]]:
        return self.stores.setdefault(path, {})

    def collection(self, path: str) -> FakeCollection:
        return FakeCollection(self.store(path))

    def document(self, path: str) -> FakeDoc:
        parent, _, leaf = path.rpartition("/")
        return FakeDoc(self.store(parent), leaf)


class FakeKms:
    """Wraps by keeping the data key, and unwraps only when the associated data matches."""

    def __init__(self) -> None:
        self.wrapped: dict[bytes, tuple[bytes, bytes]] = {}
        self.calls = 0

    def wrap(self, data_key: bytes, aad: bytes) -> bytes:
        token = os.urandom(24)
        self.wrapped[token] = (data_key, aad)
        return token

    def unwrap(self, wrapped: bytes, aad: bytes) -> bytes:
        self.calls += 1
        key, expected = self.wrapped[wrapped]
        if aad != expected:
            raise ck.ConnectionKeyError("Cloud KMS would not unwrap the key (HTTP 400)")
        return key


def seal(kms: FakeKms, uid: str, name: str, secret: str = SECRET) -> dict[str, Any]:
    aad = ck.associated_data(uid, name)
    data_key, iv = os.urandom(32), os.urandom(12)
    sealed = AESGCM(data_key).encrypt(iv, secret.encode(), aad)
    b64 = lambda raw: base64.b64encode(raw).decode()  # noqa: E731
    return {
        "v": 1,
        "alg": "AES-256-GCM",
        "wrappedKey": b64(kms.wrap(data_key, aad)),
        "iv": b64(iv),
        "ciphertext": b64(sealed),
        "kmsKeyVersion": "1",
    }
