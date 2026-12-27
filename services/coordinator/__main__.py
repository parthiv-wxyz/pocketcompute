"""Run the local coordinator with separate worker and admin Uvicorn listeners."""

from __future__ import annotations

import asyncio
import logging
import sys

import uvicorn

from .app import build_runtime, create_admin_app, create_worker_app
from .config import CoordinatorConfig


async def _serve_dual(runtime_config: CoordinatorConfig) -> None:
    runtime = build_runtime(runtime_config)
    worker_app = create_worker_app(runtime, manage_shutdown=False)
    admin_app = create_admin_app(runtime, manage_shutdown=False)

    worker_config = uvicorn.Config(
        worker_app,
        host=runtime_config.host,
        port=runtime_config.port,
        reload=False,
        ws_max_size=runtime_config.websocket_max_message_bytes,
        ws_max_queue=runtime_config.ws_max_queue,
        ws_per_message_deflate=False,
        server_header=False,
        limit_concurrency=runtime_config.ws_concurrency_limit,
    )
    admin_config = uvicorn.Config(
        admin_app,
        host=runtime_config.admin_host,
        port=runtime_config.admin_port,
        reload=False,
        ws_max_size=runtime_config.websocket_max_message_bytes,
        ws_max_queue=runtime_config.ws_max_queue,
        ws_per_message_deflate=False,
        server_header=False,
        limit_concurrency=runtime_config.ws_concurrency_limit,
    )

    worker_server = uvicorn.Server(worker_config)
    admin_server = uvicorn.Server(admin_config)

    # Disable per-server signal overrides only when coordinating both manually.
    worker_task = asyncio.create_task(worker_server.serve(), name="pocketcompute-worker-server")
    admin_task = asyncio.create_task(admin_server.serve(), name="pocketcompute-admin-server")
    try:
        done, pending = await asyncio.wait(
            {worker_task, admin_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        # If either listener stops or fails to bind, shut down the sibling cleanly.
        worker_server.should_exit = True
        admin_server.should_exit = True
        for task in done:
            task.result()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    finally:
        worker_server.should_exit = True
        admin_server.should_exit = True
        await asyncio.gather(worker_task, admin_task, return_exceptions=True)
        await runtime.shutdown()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logger = logging.getLogger(__name__)
    try:
        runtime_config = CoordinatorConfig.from_environment()
    except (OSError, ValueError) as exc:
        print(f"Coordinator startup configuration error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    logger.info(
        "Configured coordinator worker=%s:%d admin=%s:%d usb_auto_monitor=%s db=%s (admin token loaded from environment/file; not logged)",
        runtime_config.host,
        runtime_config.port,
        runtime_config.admin_host,
        runtime_config.admin_port,
        runtime_config.usb_auto_monitor,
        runtime_config.database_path,
    )
    try:
        asyncio.run(_serve_dual(runtime_config))
    except KeyboardInterrupt:
        return


if __name__ == "__main__":
    main()
