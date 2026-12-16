"""Use a fresh temp directory and a disposable registry on localhost:15987.

Run generate, register, pack, push and pull separately for each size, e.g.
.venv/bin/python tests/measure_stages.py generate 450 /tmp/empty-run-dir
The register stage requires the file registration SDK feature.
"""

import argparse
import asyncio
import os
import resource
import sys
import time
from pathlib import Path

from test_oras_client import CURATOR

from boltzmann.brain import Brain
from boltzmann.distribution.oras_client import OrasRegistryClient
from boltzmann.ingest.register import RegistrationRequest


async def measure(stage: str, size: int, root: Path) -> None:
    start = time.monotonic()
    source = root / "source.bin"
    if stage == "generate":
        root.mkdir(parents=True, exist_ok=True)
        with source.open("xb") as output:
            for _ in range(size):
                output.write(os.urandom(1 << 20))
        return
    if source.stat().st_size != size << 20:
        raise ValueError("unexpected source size")
    brain = Brain.open(root / ("consumer" if stage == "pull" else "publisher"), actor=CURATOR)
    client = OrasRegistryClient(insecure=True, upload_chunk_size=4 << 20)
    ref = f"localhost:15987/bench/size-{size}"
    if stage == "register":
        register = getattr(brain, "register_file", None)
        if register is None:
            raise RuntimeError("install the streaming registration SDK")
        register(source, RegistrationRequest(media_type="application/octet-stream", actor=CURATOR))
    elif stage == "pack":
        brain.pack()
    elif stage == "push":
        await brain.push(client, ref, "latest")
    else:
        await brain.pull(client, ref, "latest")
        if not brain.verify():
            raise RuntimeError("verification failed")
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    mib = peak / (1024**2 if sys.platform == "darwin" else 1024)
    print(f"{size} MiB {stage} RSS={mib:.2f} MiB elapsed={time.monotonic() - start:.2f}s")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("generate", "register", "pack", "push", "pull"))
    parser.add_argument("size", type=int)
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    if args.size <= 0:
        parser.error("size must be positive")
    asyncio.run(measure(args.stage, args.size, args.root))
