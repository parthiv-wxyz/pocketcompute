"""CLI entry point for the standalone Windows local CPU worker."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from .client import WindowsLocalWorker, WorkerClientConfig


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    base_url = os.getenv("POCKETCOMPUTE_COORDINATOR_URL", "http://127.0.0.1:8000").strip()
    node_id = os.getenv("POCKETCOMPUTE_WORKER_NODE_ID", "").strip()
    pinned_fp = os.getenv("POCKETCOMPUTE_COORDINATOR_FINGERPRINT", "").strip()
    token = os.getenv("POCKETCOMPUTE_WORKER_TOKEN", "").strip()
    if not token:
        token_file = os.getenv("POCKETCOMPUTE_WORKER_TOKEN_FILE", "").strip()
        if token_file:
            token = Path(token_file).read_text(encoding="utf-8").strip()
    if not node_id or not token or not pinned_fp:
        print(
            "Set POCKETCOMPUTE_WORKER_NODE_ID, POCKETCOMPUTE_WORKER_TOKEN (or _FILE), "
            "and POCKETCOMPUTE_COORDINATOR_FINGERPRINT.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    raw_pool = os.getenv("POCKETCOMPUTE_WINDOWS_POOL_SIZE", "1").strip()
    try:
        pool_size = int(raw_pool) if raw_pool else 1
    except ValueError:
        print("POCKETCOMPUTE_WINDOWS_POOL_SIZE must be an integer.", file=sys.stderr)
        raise SystemExit(1)

    worker = WindowsLocalWorker(
        WorkerClientConfig(
            base_url=base_url,
            node_id=node_id,
            access_token=token,
            pinned_fingerprint_sha256=pinned_fp,
            pool_size=pool_size,
        )
    )
    try:
        worker.run_loop()
    except KeyboardInterrupt:
        worker.stop_event.set()
    finally:
        worker.close()


if __name__ == "__main__":
    main()
