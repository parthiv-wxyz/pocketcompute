"""Run the local coordinator with Uvicorn."""

import uvicorn

from .config import CoordinatorConfig


if __name__ == "__main__":
    runtime_config = CoordinatorConfig.from_environment()
    uvicorn.run(
        "services.coordinator.app:create_app",
        factory=True,
        host=runtime_config.host,
        port=runtime_config.port,
        reload=False,
    )
