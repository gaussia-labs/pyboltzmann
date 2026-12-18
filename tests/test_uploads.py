"""Checkpoint isolation, interruption, expiry and verification."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from boltzmann.distribution.manifest import Descriptor
from boltzmann.distribution.uploads import UploadJournal, upload
from boltzmann.exceptions import DistributionError
from boltzmann.identity.digest import OciDigest

REF = "registry.test/a/b"
DATA = b"abcdefghij"
BLOB = Descriptor(media_type="application/octet-stream", digest=OciDigest.of(DATA), size=len(DATA))
DIGEST = str(BLOB.digest)


class Registry:
    prefix = "https"

    def __init__(self) -> None:
        self.identifier = str(uuid4())
        self.data = b""
        self.calls: list[str] = []
        self.interrupt_at: int | None = 8
        self.status = 204
        self.digest = DIGEST

    def do_request(self, url: str, method: str, **kwargs: Any) -> Any:
        self.calls.append(method)
        status = {"POST": 202, "GET": 204, "PATCH": 202, "PUT": 201}[method]
        if method == "GET":
            assert url.endswith(self.identifier)
            status = self.status
        elif method == "POST":
            self.data = b""
            self.identifier = str(uuid4())
        elif method == "PATCH":
            assert kwargs["headers"]["Content-Range"].startswith(f"{len(self.data)}-")
            if self.interrupt_at != 0:
                self.data += kwargs["data"]
            if len(self.data) == self.interrupt_at:
                self.interrupt_at = None
                raise ConnectionError
        else:
            assert self.data == DATA
        return SimpleNamespace(
            status_code=status,
            headers={
                "Range": f"0-{max(0, len(self.data) - 1)}",
                "Location": f"/v2/a/b/blobs/uploads/{self.identifier}?_state=secret",
                "Docker-Content-Digest": self.digest,
            },
        )


@pytest.mark.parametrize("status", [204, 404, 410])
def test_resume_uses_registry_offset_or_restarts_one_blob(tmp_path: Path, status: int) -> None:
    path = tmp_path / "blob"
    path.write_bytes(DATA)
    journal = UploadJournal(tmp_path / "progress", "alice")
    target = journal.checkpoint(REF, DIGEST)
    assert target != UploadJournal(journal.directory, "bob").checkpoint(REF, DIGEST)
    assert target != journal.checkpoint("registry.test/a/c", DIGEST)
    assert target != journal.checkpoint(REF, "other")
    registry = Registry()
    with pytest.raises(ConnectionError):
        upload(registry, REF, path, BLOB, 4, journal)
    assert target.read_text() == f"{registry.identifier} 4"
    registry.status = status
    registry.calls.clear()
    upload(registry, REF, path, BLOB, 4, journal)
    assert registry.calls == ["GET", *(["POST", "PATCH", "PATCH"] if status != 204 else []), "PATCH", "PUT"]
    assert not target.exists()


@pytest.mark.parametrize("accepted", [0, 4])
def test_first_patch_loses_its_response(tmp_path: Path, accepted: int) -> None:
    path = tmp_path / "blob"
    path.write_bytes(DATA)
    journal = UploadJournal(tmp_path / "progress", "alice")
    target = journal.checkpoint(REF, DIGEST)
    registry = Registry()
    registry.interrupt_at = accepted
    with pytest.raises(ConnectionError):
        upload(registry, REF, path, BLOB, 4, journal)
    assert target.read_text() == f"{registry.identifier} 0"
    assert registry.data == DATA[:accepted]
    registry.calls.clear()
    upload(registry, REF, path, BLOB, 4, journal)
    assert registry.calls == ["GET", *(["PATCH"] * (3 - accepted // 4)), "PUT"]
    assert registry.data == DATA
    assert not target.exists()


def test_unsupported_status_preserves_the_session(tmp_path: Path) -> None:
    path = tmp_path / "blob"
    path.write_bytes(DATA)
    journal = UploadJournal(tmp_path / "progress", "alice")
    target = journal.checkpoint(REF, DIGEST)
    registry = Registry()
    with pytest.raises(ConnectionError):
        upload(registry, REF, path, BLOB, 4, journal)
    checkpoint = target.read_bytes()
    registry.calls.clear()
    registry.status = 405
    with pytest.raises(DistributionError, match="405"):
        upload(registry, REF, path, BLOB, 4, journal)
    assert registry.calls == ["GET"]
    assert target.read_bytes() == checkpoint
    registry.status = 204
    upload(registry, REF, path, BLOB, 4, journal)
    assert registry.calls == ["GET", "GET", "PATCH", "PUT"]


def test_wrong_final_digest_is_not_success(tmp_path: Path) -> None:
    path = tmp_path / "blob"
    path.write_bytes(DATA)
    registry = Registry()
    registry.interrupt_at = None
    registry.digest = "wrong"
    with pytest.raises(DistributionError, match="digest"):
        upload(registry, REF, path, BLOB, 4, UploadJournal(tmp_path / "progress", "alice"))


def test_login_cannot_change_the_journal_principal(tmp_path: Path) -> None:
    from boltzmann.distribution.oras_client import OrasRegistryClient

    client = OrasRegistryClient(upload_chunk_size=4, upload_journal=UploadJournal(tmp_path, "alice"))
    with pytest.raises(DistributionError, match="publisher"):
        client.login("bob", "test")


@pytest.mark.parametrize("lost_patch", [1, 2])
async def test_lost_acknowledgment_on_distribution(
    lost_patch: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Set PYBOLTZMANN_TEST_REGISTRY_PORT to a disposable loopback registry:3 port."""
    import os

    import requests

    from boltzmann.blocks.provenance import Actor, ActorKind
    from boltzmann.brain import Brain
    from boltzmann.distribution.oras_client import OrasRegistryClient
    from boltzmann.ingest.register import RegistrationRequest

    port = os.getenv("PYBOLTZMANN_TEST_REGISTRY_PORT")
    if not port:
        pytest.skip("requires a disposable local registry")
    reference = f"127.0.0.1:{int(port)}/smoke/{uuid4().hex}"
    chunk = 4 << 20
    actor = Actor(id="fixture@example.org", kind=ActorKind.HUMAN)
    brain = Brain.open(tmp_path / "publisher", actor=actor)
    brain.register(os.urandom(9 << 20), RegistrationRequest(media_type="application/octet-stream", actor=actor))
    journal = UploadJournal(tmp_path / "sessions", actor.id)
    patches: list[str] = []

    def client() -> OrasRegistryClient:
        transport = OrasRegistryClient(insecure=True, upload_chunk_size=chunk, upload_journal=journal)
        request.addfinalizer(transport.registry.session.close)
        send = transport.registry.do_request

        def intercept(url: str, method: str, **kwargs: Any) -> Any:
            response = send(url, method, **kwargs)
            if method == "PATCH":
                assert response.status_code == 202
                patches.append(kwargs["headers"]["Content-Range"])
                if len(patches) == lost_patch:
                    response.close()
                    raise ConnectionError("lost acknowledgment")
            return response

        monkeypatch.setattr(transport.registry, "do_request", intercept)
        return transport

    with pytest.raises(ConnectionError, match="lost acknowledgment"):
        await brain.push(client(), reference, "v1")
    (checkpoint,) = journal.directory.iterdir()
    assert checkpoint.read_text().split()[1] == str((lost_patch - 1) * chunk)
    host, name = reference.split("/", 1)
    with requests.get(f"http://{host}/v2/{name}/manifests/v1", timeout=5) as missing:
        assert missing.status_code == 404
    await brain.push(client(), reference, "v1")
    assert [int(r.split("-")[0]) for r in patches] == [0, chunk, 2 * chunk]
    assert not list(journal.directory.iterdir())
    consumer = Brain.open(tmp_path / "consumer", actor=actor)
    reader = OrasRegistryClient(insecure=True)
    request.addfinalizer(reader.registry.session.close)
    await consumer.pull(reader, reference, "v1")
    assert consumer.verify()
    assert consumer.snapshot().digest == brain.snapshot().digest
