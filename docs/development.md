# Development Runtime

## Official Python runtime

PocketCompute uses Python 3.15.2 for the FastAPI coordinator and all
Python-based worker components. This supersedes the former Python 3.11 ADR.
The Windows Tauri/React and Android Kotlin/Compose decisions are unchanged.

Create the project environment with:

```powershell
py -3.15 -m venv .venv
```

On the audited machine, `py.exe` currently reports `No installed Python found!`
for `py -3.15` even though the direct Python executable and the existing
`.venv` both run Python 3.15.2. This is a Windows launcher registration issue,
not permission to change the project runtime. If needed, repair the environment
with the directly installed Python 3.15.2 executable and document the launcher
issue.

Activate and install verified dependencies:

```powershell
.\.venv\Scripts\Activate.ps1
python -m pip install fastapi uvicorn pydantic numpy opencv-python-headless pillow torch scikit-learn psutil pytest httpx websockets
```

Never silently substitute Python 3.11. If a package lacks a Python 3.15.2
compatible wheel, record the exact package/version failure and investigate an
alternative before changing the runtime or dependency set.

The Milestone 1 coordinator manifest is
`services/coordinator/requirements.txt`. It intentionally contains only the
backend foundation dependencies. OpenCV is not used by this coordinator yet;
when a future backend component requires it, add `opencv-python-headless`, not
the GUI-enabled `opencv-python` package. The explicit `websockets` dependency
provides Uvicorn's WebSocket backend for local worker connections and smoke
tests.

## Coordinator startup configuration

`python -m services.coordinator` requires `POCKETCOMPUTE_ADMIN_TOKEN` or
`POCKETCOMPUTE_ADMIN_TOKEN_FILE`; it does not create an inaccessible ephemeral
admin credential. The safe default bind is `127.0.0.1:8000`. For deliberate
LAN development, set both `POCKETCOMPUTE_HOST` and `POCKETCOMPUTE_PORT`
explicitly, and do not treat network location as authentication.

## Verification recorded 2026-12-16

The `.venv` interpreter reported Python 3.15.2. PyPI resolution found compatible
Windows wheels for every requested package, and the installed environment passed
`python -m pip check` with `No broken requirements found.`

Verified imports and versions:

| Package | Version |
|---|---:|
| fastapi | 0.168.1 |
| uvicorn | 0.58.0 |
| pydantic | 2.14.4 |
| numpy | 2.5.5 |
| opencv-python-headless (`cv2`) | 5.1.0 (`5.1.0.95`) |
| Pillow | 13.0.0 |
| PyTorch | 2.15.0+cpu |
| scikit-learn | 1.10.0 |
| scipy | 1.18.1 |
| psutil | 7.2.2 |
| pytest | 9.2.0 |
| httpx | 0.29.0 |
| websockets | 17.4 |
| aiosqlite | 0.22.1 |
| jsonschema | 4.26.0 |

An earlier concurrent pip run encountered a transient Windows `WinError 32` file
lock on a PyTorch vendored template file, which was resolved on the subsequent
binary-only `torch` install (exit code `0`). `python -m pip check` passed with
`No broken requirements found.`, and FastAPI/NumPy/PyTorch import and sanity
checks passed. Note: `starlette.testclient` logs a deprecation warning when
using `httpx` instead of `httpx2`.

Milestone 1 has 34 backend tests. The full suite passes under Python 3.15.2.
HTTP tests use `httpx.AsyncClient` with `ASGITransport` because Starlette's
`TestClient` emits a deprecation warning with the installed httpx stack. The
WebSocket tests necessarily use `TestClient` and currently produce that single
non-failing warning; it is documented rather than suppressed.
