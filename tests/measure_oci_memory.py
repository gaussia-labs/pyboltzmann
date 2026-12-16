"""Measure peak RSS using a disposable loopback registry and synthetic binary data.

    docker run -d --rm --name sdk-rss -p 127.0.0.1:15987:5000 registry:3
    for size in 8 64 450; do
        .venv/bin/python tests/measure_oci_memory.py push "$size" &&
        .venv/bin/python tests/measure_oci_memory.py pull "$size"
    done
    docker stop sdk-rss

Use separate processes so the ingest/pack peak cannot mask pull regressions.
The push figure includes creating the input in memory. Requires the test extras.
"""

import argparse
import asyncio
import os
import resource
import sys
import tempfile
from pathlib import Path

from test_oras_client import CURATOR, llm

from boltzmann.brain import Brain
from boltzmann.distribution.oras_client import OrasRegistryClient
from boltzmann.ingest.register import RegistrationRequest


async def measure(operation: str, size: int) -> None:
    with tempfile.TemporaryDirectory() as path:
        brain = Brain.open(Path(path) / "brain", actor=CURATOR)
        client = OrasRegistryClient(insecure=True, upload_chunk_size=4 << 20)
        ref = "localhost:15987/sfumato/test"
        tag = f"v{size}"
        if operation == "push":
            request = RegistrationRequest(media_type="application/pdf", actor=CURATOR)
            brain.ingest(os.urandom(size << 20), request, llm)
            await brain.push(client, ref, tag)
        else:
            await brain.pull(client, ref, tag)
            if not brain.verify():
                raise RuntimeError("verification failed")
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        mib = peak / (1024**2 if sys.platform == "darwin" else 1024)
        print(f"{operation} {size} MiB, peak RSS {mib:.2f} MiB")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("push", "pull"))
    parser.add_argument("size", type=int, help="input size in MiB")
    args = parser.parse_args()
    if args.size < 1:
        parser.error("size must be positive")
    asyncio.run(measure(args.operation, args.size))
