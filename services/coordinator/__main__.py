"""Run the local coordinator with Uvicorn."""

import logging
import sys

import uvicorn

from .config import CoordinatorConfig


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
        "Configured coordinator bind=%s:%d usb_auto_monitor=%s db=%s (admin token loaded from environment/file; not logged)",
        runtime_config.host,
        runtime_config.port,
        runtime_config.usb_auto_monitor,
        runtime_config.database_path,
    )
    uvicorn.run(
        "services.coordinator.app:create_app",
        factory=True,
        host=runtime_config.host,
        port=runtime_config.port,
        reload=False,
    )


if __name__ == "__main__":
    main()
