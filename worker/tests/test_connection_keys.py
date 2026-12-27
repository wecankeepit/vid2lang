"""Opening a user's stored connection key: the format, its refusals, and that it never leaks.

The format is the one in (`packages/shared/src/connectionKeys.ts`): a random 32-byte data key
encrypts the secret with AES-256-GCM (tag last), Cloud KMS wraps the data key, and the associated
data at both layers is `vid2lang/connection/{uid}/{name}`. The KMS call is replaced here by a
stand-in that checks the associated data it is given, as KMS does.
"""

from __future__ import annotations

import base64
import copy
import json
import logging
import pickle
from pathlib import Path
from typing import Any

import pytest
from openrouter_fakes import SECRET, FakeDb, FakeKms, seal

from vid2lang_worker import connection_keys as ck


class TestTheFormat:
    def test_the_associated_data_is_the_agreed_bytes(self) -> None:
        assert ck.associated_data("u1", "openrouter") == b"vid2lang/connection/u1/openrouter"

    def test_a_key_opens_for_its_own_user_and_connection(self) -> None:
        kms = FakeKms()
        secret = ck.open_envelope(seal(kms, "u1", "openrouter"), "u1", "openrouter", kms.unwrap)
        assert secret.reveal() == SECRET

    def test_a_document_copied_to_another_user_opens_to_nothing(self) -> None:
        kms = FakeKms()
        envelope = seal(kms, "u1", "openrouter")
        with pytest.raises(ck.ConnectionKeyError):
            ck.open_envelope(envelope, "u2", "openrouter", kms.unwrap)

    def test_a_document_copied_to_another_connection_name_opens_to_nothing(self) -> None:
        kms = FakeKms()
        envelope = seal(kms, "u1", "openrouter")
        with pytest.raises(ck.ConnectionKeyError):
            ck.open_envelope(envelope, "u1", "bloomwinnow", kms.unwrap)

    def test_the_aesgcm_layer_alone_also_binds_the_user(self) -> None:
        """A KMS that wrongly unwraps for anyone still cannot open another user's secret."""
        kms = FakeKms()
        envelope = seal(kms, "u1", "openrouter")
        lenient = lambda wrapped, _aad: kms.wrapped[wrapped][0]  # noqa: E731
        with pytest.raises(ck.ConnectionKeyError, match="does not open"):
            ck.open_envelope(envelope, "u2", "openrouter", lenient)

    @pytest.mark.parametrize(
        ("field", "value"),
        [("v", 2), ("v", None), ("alg", "AES-128-GCM"), ("alg", None)],
    )
    def test_a_version_or_algorithm_it_does_not_know_is_refused(
        self, field: str, value: Any
    ) -> None:
        kms = FakeKms()
        envelope = seal(kms, "u1", "openrouter")
        envelope[field] = value
        with pytest.raises(ck.ConnectionKeyError, match="not"):
            ck.open_envelope(envelope, "u1", "openrouter", kms.unwrap)
        assert kms.calls == 0, "KMS is not called for an envelope that is refused up front"

    @pytest.mark.parametrize("field", ["wrappedKey", "iv", "ciphertext"])
    def test_a_missing_or_malformed_field_is_refused_in_words(self, field: str) -> None:
        kms = FakeKms()
        for bad in (None, "", "not base64!!"):
            envelope = seal(kms, "u1", "openrouter")
            envelope[field] = bad
            with pytest.raises(ck.ConnectionKeyError, match=field):
                ck.open_envelope(envelope, "u1", "openrouter", kms.unwrap)

    def test_a_tampered_ciphertext_does_not_open(self) -> None:
        kms = FakeKms()
        envelope = seal(kms, "u1", "openrouter")
        raw = bytearray(base64.b64decode(envelope["ciphertext"]))
        raw[0] ^= 1
        envelope["ciphertext"] = base64.b64encode(bytes(raw)).decode()
        with pytest.raises(ck.ConnectionKeyError, match="does not open"):
            ck.open_envelope(envelope, "u1", "openrouter", kms.unwrap)

    def test_a_short_iv_or_data_key_is_refused(self) -> None:
        kms = FakeKms()
        envelope = seal(kms, "u1", "openrouter")
        envelope["iv"] = base64.b64encode(b"short").decode()
        with pytest.raises(ck.ConnectionKeyError, match="12 bytes"):
            ck.open_envelope(envelope, "u1", "openrouter", kms.unwrap)
        envelope = seal(kms, "u1", "openrouter")
        with pytest.raises(ck.ConnectionKeyError, match="32 bytes"):
            ck.open_envelope(envelope, "u1", "openrouter", lambda _w, _a: b"x" * 16)

    def test_the_known_answer_vector_the_typescript_side_also_opens(self) -> None:
        """A fixed data key, iv and AAD with the ciphertext they produce. If this side and the
        sealing side disagreed about where the tag sits or what the AAD is, it fails here and
        not on the first real key."""
        fixtures = Path(__file__).resolve().parents[2] / "packages/shared/test/fixtures"
        vector = json.loads((fixtures / "connection-key-vector.json").read_text())
        data_key = bytes.fromhex(vector["dataKeyHex"])
        assert ck.associated_data(vector["uid"], vector["name"]).decode() == vector["aad"]
        assert base64.b64encode(vector["aad"].encode()).decode() == vector["aadBase64"]
        assert base64.b64encode(bytes.fromhex(vector["ivHex"])).decode() == vector["ivBase64"]
        envelope = {
            "v": 1,
            "alg": "AES-256-GCM",
            "wrappedKey": base64.b64encode(b"wrapped").decode(),
            "iv": vector["ivBase64"],
            "ciphertext": vector["ciphertext"],
        }
        seen: list[bytes] = []

        def unwrap(wrapped: bytes, aad: bytes) -> bytes:
            seen.append(aad)
            return data_key

        secret = ck.open_envelope(envelope, vector["uid"], vector["name"], unwrap)
        assert secret.reveal() == vector["secret"]
        assert seen == [vector["aad"].encode()], "KMS is given the same AAD"


class TestTheDataKeyIsZeroed:
    def test_the_unwrapped_bytes_are_overwritten_after_use(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        kms = FakeKms()
        envelope = seal(kms, "u1", "openrouter")
        seen: list[bytearray] = []
        real = bytearray

        class Spy(bytearray):
            def __init__(self, *a: Any) -> None:
                super().__init__(*a)
                seen.append(self)

        monkeypatch.setattr(ck, "bytearray", Spy, raising=False)
        ck.open_envelope(envelope, "u1", "openrouter", kms.unwrap)
        assert seen and all(set(buffer) == {0} for buffer in seen)
        assert real is bytearray


class TestLoading:
    def test_no_document_is_no_key(self) -> None:
        kms = FakeKms()
        assert ck.load_connection_key(FakeDb(), "u1", "openrouter", kms.unwrap) is None
        assert kms.calls == 0

    def test_a_stored_document_is_opened(self) -> None:
        kms, db = FakeKms(), FakeDb()
        db.document("users/u1/connectionKeys/openrouter").set(seal(kms, "u1", "openrouter"))
        got = ck.load_connection_key(db, "u1", "openrouter", kms.unwrap)
        assert got is not None and got.reveal() == SECRET

    def test_a_document_that_will_not_open_raises_rather_than_reading_as_no_key(self) -> None:
        kms, db = FakeKms(), FakeDb()
        envelope = seal(kms, "u1", "openrouter")
        envelope["v"] = 9
        db.document("users/u1/connectionKeys/openrouter").set(envelope)
        with pytest.raises(ck.ConnectionKeyError):
            ck.load_connection_key(db, "u1", "openrouter", kms.unwrap)

    def test_nothing_is_cached_each_load_asks_kms_again(self) -> None:
        kms, db = FakeKms(), FakeDb()
        db.document("users/u1/connectionKeys/openrouter").set(seal(kms, "u1", "openrouter"))
        access = ck.KeyAccess(db, "u1", kms.unwrap)
        access()
        access()
        assert kms.calls == 2


class TestTheSecretDoesNotPrint:
    def test_every_way_of_formatting_it(self) -> None:
        secret = ck.Secret(SECRET)
        for text in (
            repr(secret),
            str(secret),
            f"{secret}",
            f"{secret!r}",
            "%s %r" % (secret, secret),  # noqa: UP031
            "{}".format(secret),  # noqa: UP032
            json.dumps({"k": repr(secret)}),
            repr([secret]),
            repr({"k": secret}),
        ):
            assert SECRET not in text and "TOPSECRET" not in text

    def test_it_cannot_be_pickled_or_copied_into_a_document(self) -> None:
        secret = ck.Secret(SECRET)
        with pytest.raises(TypeError):
            pickle.dumps(secret)
        with pytest.raises(TypeError):
            copy.deepcopy(secret)
        with pytest.raises(TypeError):
            json.dumps({"k": secret})

    def test_it_cannot_be_changed(self) -> None:
        with pytest.raises(AttributeError):
            ck.Secret(SECRET)._value = "x"  # type: ignore[misc]

    def test_a_failed_open_names_no_key_material(self, caplog: pytest.LogCaptureFixture) -> None:
        kms = FakeKms()
        envelope = seal(kms, "u1", "openrouter")
        with caplog.at_level(logging.DEBUG), pytest.raises(ck.ConnectionKeyError) as caught:
            ck.open_envelope(envelope, "u2", "openrouter", kms.unwrap)
        everything = str(caught.value) + repr(caught.value.__cause__) + caplog.text
        for piece in (SECRET, envelope["wrappedKey"], envelope["ciphertext"], envelope["iv"]):
            assert piece not in everything
        assert caught.value.__cause__ is None or SECRET not in repr(caught.value.__cause__)
