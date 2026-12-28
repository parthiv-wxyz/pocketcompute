"""PocketCompute standalone Windows local CPU worker (Stage 4 / Stage 4.2)."""

from .client import CoordinatorIdentityError, WindowsLocalWorker, WorkerClientConfig
from .executor import (
    DEFAULT_POOL_SIZE,
    MAX_ALLOWED_POOL_SIZE,
    ExecutionOutcome,
    PoolClosedError,
    PoolQueueFullError,
    ReusableWorkerPool,
    execute_unit_isolated,
    execute_unit_spawn_once,
)

__all__ = [
    "CoordinatorIdentityError",
    "DEFAULT_POOL_SIZE",
    "ExecutionOutcome",
    "MAX_ALLOWED_POOL_SIZE",
    "PoolClosedError",
    "PoolQueueFullError",
    "ReusableWorkerPool",
    "WindowsLocalWorker",
    "WorkerClientConfig",
    "execute_unit_isolated",
    "execute_unit_spawn_once",
]
