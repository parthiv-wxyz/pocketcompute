"""Run the local coordinator with Uvicorn."""

import uvicorn


if __name__ == "__main__":
    uvicorn.run("services.coordinator.app:app", host="127.0.0.1", port=8000, reload=False)
