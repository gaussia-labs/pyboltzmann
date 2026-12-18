"""Opt-in resumable uploads for registries with Distribution-style UUID sessions."""

from __future__ import annotations

import hashlib
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urljoin, urlsplit
from uuid import UUID

from boltzmann.distribution.manifest import Descriptor
from boltzmann.exceptions import DistributionError


@dataclass(frozen=True)
class UploadJournal:
    """One publisher's local progress directory. Never store signed Location queries."""

    directory: Path
    owner: str

    def checkpoint(self, reference: str, digest: str) -> Path:
        """Scope the session by principal, repository and immutable blob."""
        if not self.owner.strip():
            raise ValueError("upload owner is required")
        key = hashlib.sha256(repr((self.owner, reference, digest)).encode()).hexdigest()
        return self.directory / key


def _location(base: str, response: Any) -> tuple[str, str]:
    url = urljoin(base, response.headers.get("Location", ""))
    target = urlsplit(url)
    endpoint = urlsplit(base)
    if (target.scheme, target.netloc) != (endpoint.scheme, endpoint.netloc):
        raise DistributionError("upload session changed registry")
    identifier = target.path.removeprefix(endpoint.path)
    try:
        parsed = UUID(identifier)
    except ValueError:
        raise DistributionError("invalid upload session identifier") from None
    if str(parsed) != identifier:
        raise DistributionError("noncanonical upload session identifier")
    return url, identifier


def _offset(response: Any) -> int:
    start, sep, end = response.headers.get("Range", "").removeprefix("bytes=").partition("-")
    if start != "0" or not sep or not end.isdecimal():
        raise DistributionError("registry did not confirm an upload range")
    return int(end) + 1


def _save(checkpoint: Path, identifier: str, offset: int) -> None:
    checkpoint.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=checkpoint.parent, delete=False) as file:
        tmp = Path(file.name)
        try:
            file.write(f"{identifier} {offset}".encode())
            file.close()
            tmp.replace(checkpoint)
        finally:
            tmp.unlink(missing_ok=True)


def upload(
    registry: Any, reference: str, path: Path, descriptor: Descriptor, chunk_size: int, journal: UploadJournal
) -> Any:
    """Finish a confirmed session or restart this blob once if the session has expired."""
    digest, size = str(descriptor.digest), descriptor.size
    checkpoint = journal.checkpoint(reference, digest)
    host, _, name = reference.partition("/")
    base = f"{registry.prefix}://{host}/v2/{name}/blobs/uploads/"
    if path.stat().st_size != size:
        raise DistributionError("upload size mismatch")
    for _ in range(2):
        offset = 0
        if checkpoint.exists():
            try:
                saved, count = checkpoint.read_text().split()
                session_id = str(UUID(saved))
                confirmed = int(count)
            except ValueError:
                raise DistributionError("invalid upload checkpoint") from None
            status = registry.do_request(base + session_id, "GET", headers={})
            if status.status_code in (404, 410):
                checkpoint.unlink(missing_ok=True)
                continue
            if status.status_code == 405:
                raise DistributionError("registry does not support upload status queries (405)")
            if status.status_code != 204:
                raise DistributionError(f"upload status failed with {status.status_code}")
            url, identifier = _location(base, status)
            offset = _offset(status)
            # Distribution also uses Range 0-0 for an empty session. Without an acknowledged
            # byte, retry at zero with an explicit Content-Range so we never skip the first byte.
            if confirmed == 0 and offset == 1:
                offset = 0
            if identifier != session_id or not 0 <= confirmed <= offset <= size:
                raise DistributionError("inconsistent upload session progress")
        else:
            response = registry.do_request(base, "POST", headers={"Content-Length": "0"})
            if response.status_code != 202:
                raise DistributionError(f"upload creation failed with {response.status_code}")
            url, identifier = _location(base, response)
            _save(checkpoint, identifier, offset)

        with path.open("rb") as source:
            source.seek(offset)
            while offset < size:
                chunk = source.read(min(size - offset, chunk_size))
                if not chunk:
                    raise DistributionError("truncated upload source")
                end = offset + len(chunk)
                response = registry.do_request(
                    url,
                    "PATCH",
                    data=chunk,
                    headers={"Content-Type": "application/octet-stream", "Content-Range": f"{offset}-{end - 1}"},
                )
                if response.status_code in (404, 410):
                    break
                if response.status_code != 202 or _offset(response) != end:
                    raise DistributionError("unconfirmed upload chunk")
                url, received = _location(base, response)
                if received != identifier:
                    raise DistributionError("upload session changed unexpectedly")
                offset = end
                _save(checkpoint, identifier, offset)
            else:
                separator = "&" if urlsplit(url).query else "?"
                final = registry.do_request(url + separator + urlencode({"digest": digest}), "PUT", headers={})
                if final.status_code not in (404, 410):
                    if final.status_code != 201 or final.headers.get("Docker-Content-Digest") != digest:
                        raise DistributionError("registry did not confirm the uploaded digest")
                    checkpoint.unlink(missing_ok=True)
                    return final
        checkpoint.unlink(missing_ok=True)
    raise DistributionError("upload session expired repeatedly")
