# Android Worker Foundation

## Scope

Milestone 2 preparation establishes a minimal native Kotlin/Jetpack Compose
application in `apps/android-worker`. Stage 1 adds development-only USB/ADB
connectivity validation, but does not implement pairing, worker
authentication, WebSocket communication, task execution, scheduling, transfer,
or result aggregation.

## CPU-first execution policy

The initial Android release is CPU-only. Future worker components may profile
CPU architecture and topology, logical processors, memory pressure, battery and
charging state, thermal status, and application resource limits. Runtime
profiling must use measured device values; static hardware claims are not a
substitute for profiling.

The worker should expose an execution-backend abstraction so the CPU backend
remains independent from a future optional GPU backend. GPU metadata may be
reported separately, but OpenGL ES support is only a UI-rendering capability
and must not be advertised as GPU compute support.

The current profiler collects a renderer/vendor string through a temporary
OpenGL ES metadata context when the platform permits it. This is display
metadata only; it is never mapped to compute support. Future GPU work requires
a separate milestone, compatibility checks, distinct performance and thermal
benchmarks, and explicit project-owner approval. No
GPU compute dependency or implementation is part of this foundation.

## Toolchain

- JDK 17.0.21.1 (Eclipse Temurin)
- Gradle Wrapper 8.10
- Android Gradle Plugin 8.7.3
- Kotlin 2.0.21
- Jetpack Compose BOM 2024.09.03
- Compile SDK 35, minimum SDK 31, target SDK 35

The project is a single Android application module. It uses the existing
physical-device CLI workflow and does not require Android Studio or an
emulator.

## Capability profiler

`profile/AndroidHardwareProfiler` takes one read-only snapshot when the
overview screen is created. It uses Android public APIs for version, memory,
battery, thermal status, and app storage, and safely reports unavailable values
when an API or sensor is absent. CPU topology is retained as kernel topology
metadata when readable; physical-core count remains unknown unless a reliable
platform source is available. `ProtocolCapabilityMapper` maps only fields
already defined by `shared/protocol/models.py` and rejects incomplete profiles
rather than inventing measurements.

## Stage 1 USB connectivity

The Windows-side `services/coordinator/adb.py` adapter invokes only fixed ADB
argument lists with `shell=False`. It parses `adb devices -l`, distinguishes
authorized, unauthorized, offline, and unknown states, rejects ambiguous
multiple-authorized-device selection, and manages `adb reverse` with bounded
retries and cleanup. `UsbTransportManager` tracks USB availability and reverse
forwarding independently from pairing and application registration.

The Android app uses a configurable loopback endpoint, defaulting to
`http://127.0.0.1:8000`. It checks health and handshake, then posts app/device
identity to `POST /api/v1/connectivity/announce`. The coordinator accepts this
announcement only from a loopback client. The endpoint is intentionally not an
authentication or pairing mechanism; ADB authorization and USB presence do not
establish application trust. The Android client uses bounded retries, explicit
timeouts, and disconnects when the activity is disposed.

Loopback enforcement uses the direct request client address. A deployment must
not place an untrusted reverse proxy in front of this development-only endpoint
unless it preserves and securely authenticates the original client address.

For a physical-device test, enable USB debugging, accept the RSA authorization
prompt, verify `adb devices -l` reports `device`, establish the reverse rule,
start the coordinator on loopback, and launch the worker. Unauthorized,
offline, absent, or disconnected devices are reported as transport failures.
