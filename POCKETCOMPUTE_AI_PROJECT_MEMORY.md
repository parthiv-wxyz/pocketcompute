# PocketCompute --- Shared Project Memory & AI Development Brief

**Document purpose:** This file is the portable source of truth for AI
coding assistants working on PocketCompute. Keep it in the project
repository and provide it to Codex, Antigravity, or another AI assistant
at the start of a new session.

**Project status:** Concept and planning; implementation has not yet
been established by this document.

**Project principle:** Build a realistic, working,
zero-software-licensing-cost prototype first. The first product release
contains only a Windows application and an Android application. Keep the
architecture extensible to other platforms, but do not build or advertise
those platform versions as part of the current release.

------------------------------------------------------------------------

## 1. Project identity

**Project name:** PocketCompute

**Proposed title:**

> PocketCompute: An Adaptive Heterogeneous Computing Platform for
> Collaborative Machine Learning Using PCs and Android Devices

**Short description:**

PocketCompute is a desktop-and-mobile application that allows a Windows
PC to share suitable, independent machine-learning and data-processing
workloads with a connected Android phone. It profiles both devices,
checks whether each device can execute a task, divides compatible
workloads into work units, transfers the required data efficiently,
executes tasks on both devices, collects the results, and compares
distributed execution with PC-only execution.

The Android phone is a secondary compute worker. The Windows PC is the
master and may also execute work locally.

This is a general-purpose ML workload orchestration project. It is **not
a YOLO-only application**, not merely a file-transfer utility, and not a
system that combines the RAM or GPUs of two devices into one virtual
computer.

------------------------------------------------------------------------

## 2. Main goal

Build the first working release with **exactly two supported platform versions**: Windows and Android. It has two user interfaces:

1.  A Windows desktop application for configuration, device management,
    workload submission, scheduling, monitoring, and results.
2.  An Android application for device pairing, capability reporting,
    worker controls, assigned-task status, resource monitoring, and
    connection management.

The application should:

1.  Discover or connect to the Android phone.
2.  Exchange device and runtime capability information.
3.  Benchmark or estimate the available resources of both devices.
4.  Check whether a selected workload is compatible with each device.
5.  Determine whether the workload can be split into independent tasks.
6.  Estimate the cost of transferring input data and returning results.
7.  Decide which work should run on the PC and which should run on the
    phone.
8.  Transfer data efficiently.
9.  Execute work on both devices.
10. Collect, validate, and combine results.
11. Show performance, transfer overhead, resource usage, and
    correctness.
12. Allow comparison against a PC-only baseline.

**Primary objective:** demonstrate practical collaborative computing and
measurable workload distribution. Do not promise that using the phone
will always make execution faster. A successful result may instead
reduce PC CPU load, provided the trade-off is reported honestly.

------------------------------------------------------------------------

## 3. Scope and workload coverage

PocketCompute must be designed for multiple ML domains. Do not hard-code
the architecture around one model, dataset, framework, or
computer-vision project.

Potential workload categories:

### Computer vision

-   Image decoding, resizing, normalization, and format conversion.
-   Dataset validation and preprocessing.
-   Supported image augmentation.
-   Video frame extraction and preprocessing.
-   Independent feature extraction.
-   Independent CPU inference when runtime and model compatibility are
    verified.

### Natural language processing

-   Text cleaning and normalization.
-   Tokenisation and chunking.
-   Dataset preparation.
-   Independent CPU preprocessing or inference where compatible.

### Tabular machine learning

-   Dataset cleaning and validation.
-   Feature engineering and batch transformations.
-   Data format conversion where dependencies are supported.
-   Independent feature/statistical computations.

### Audio and other data workloads

-   Audio segmentation and resampling.
-   Feature computation.
-   Dataset preparation and validation.
-   Other independent CPU-bound data transformations.

### Later possibilities

-   Independent hyperparameter experiments.
-   Multiple Android workers.
-   More advanced inference runtimes.
-   Carefully scoped training-related tasks.

A workload is not supported merely because its framework name appears in
the project documentation. Compatibility must be tested for the exact
operation, runtime, model, dependencies, architecture, and memory
requirement.

### Initial demonstration requirements

The first meaningful demonstration should include:

-   One computer-vision preprocessing task.
-   At least one non-image task, such as text preprocessing or tabular
    batch transformation.
-   PC-only execution.
-   PC-plus-phone execution.
-   Result correctness checks.
-   A breakdown of transfer time and compute time.

YOLOv5 or road-damage image preprocessing may be used as one example
because it is a familiar workload, but it must remain only one optional
demonstration.

------------------------------------------------------------------------

## 4. Hardware and development environment

These are the currently known development devices. Verify actual values
in software rather than hard-coding them.

### Windows PC

-   Device: HP 240 14-inch G9 Notebook PC.
-   OS: Windows 11 Home.
-   CPU: Intel Core i3-1215U, 12th generation.
-   RAM: 8 GB installed.
-   Storage: 256 GB SSD.
-   Role: master, scheduler, local worker, desktop UI, and primary ML
    environment.

### Android phone

-   Device: Infinix Zero 5G 2022.
-   SoC: MediaTek Dimensity 900.
-   RAM: 8 GB.
-   OS: Android 12 (reported; detect at runtime).
-   GPU: Mali-G68 MC4.
-   Root: not rooted.
-   Role: secondary worker and mobile UI.

### Hardware constraints

-   The phone has limited sustained thermal headroom compared with a
    desktop/workstation.
-   Android may restrict background execution and can terminate
    processes.
-   The phone's available memory is less than its advertised physical
    RAM because Android and other apps use memory.
-   Do not assume the phone's GPU can run CUDA. Mali is not an NVIDIA
    CUDA GPU.
-   Do not assume every desktop Python/ML package can run on Android.
-   Check the actual USB connection mode, cable, driver, and measured
    throughput. Do not claim a particular USB speed without measuring
    it.
-   Avoid development workflows that require several heavy emulators or
    simultaneous large ML training runs on the 8 GB laptop.

------------------------------------------------------------------------

## 5. Architecture direction

Use a **Master--Worker architecture with task-level parallelism**.

-   Windows PC: master, scheduler, local executor, desktop interface.
-   Android phone: worker, capability reporter, task executor, mobile
    interface.
-   The PC can execute work itself; it is not only a coordinator.
-   The phone executes only explicitly supported, registered tasks.
-   The system divides suitable jobs into independent work units and
    aggregates their outputs.

### Separate the system into logical layers

1.  **Desktop UI:** device connection, workload selection,
    configuration, status, monitoring, and results.
2.  **Orchestration/API layer:** job lifecycle, task definitions,
    scheduling, device registry, and communication.
3.  **Capability and compatibility layer:** device profiling, runtime
    discovery, task requirements, and eligibility decisions.
4.  **Transfer layer:** file streaming, chunking, checksums, caching,
    and transport selection.
5.  **Execution layer:** PC executor and Android worker handlers.
6.  **Result layer:** output validation, aggregation, persistence, and
    benchmarking.

Keep the transport implementation separate from scheduling and execution
so Wi-Fi and USB can use the same task protocol.

### Conceptual workflow

``` text
User selects workload and dataset
              |
              v
      Inspect task requirements
              |
              v
 Profile PC and Android capabilities
              |
              v
 Check runtime and task compatibility
              |
              v
 Estimate compute + transfer costs
              |
              v
       Create independent work units
              |
        +-----+------+
        |            |
        v            v
   PC executor   Android worker
        |            |
        +-----+------+
              |
              v
      Collect and validate results
              |
              v
      Aggregate, benchmark, display
```

------------------------------------------------------------------------

## 6. Device profiling and compatibility are core requirements

Do not allocate tasks using a fixed 50:50 split. The system must inspect
both devices and the specific workload.

### Device profiling

Collect what is available and reliable:

-   CPU architecture and model.
-   Logical/physical core information where available.
-   CPU utilisation and load.
-   Total and available RAM.
-   Storage capacity and free space.
-   OS and OS version.
-   GPU/vendor information where available.
-   Installed or available ML runtimes.
-   Battery level and charging state on Android.
-   Thermal information where Android exposes reliable readings.
-   Connection type and measured network/transfer performance.

### Task requirement description

Each registered task handler should declare:

-   Task ID and version.
-   Supported input and output formats.
-   Required libraries and runtime.
-   Supported OS and CPU architectures.
-   Model/operator requirements, if applicable.
-   Estimated memory needs.
-   CPU/thread requirements.
-   Whether the task is divisible into independent work units.
-   Whether outputs can be combined independently.
-   Expected input/output size or a way to estimate it.
-   Timeout and resource limits.
-   Whether the handler is supported on PC, Android, or both.

### Compatibility decision

Before scheduling, report:

-   Compatible / incompatible / unknown.
-   Why the device is eligible or ineligible.
-   Missing dependency or runtime, if any.
-   Memory or architecture limitation.
-   Whether the workload can be split.
-   Whether remote execution is expected to be worthwhile after transfer
    overhead.

Unknown compatibility must not be treated as confirmed compatibility.
Fail safely and explain the reason to the user.

------------------------------------------------------------------------

## 7. Workload allocation and scheduling

The initial scheduler should be deterministic, rule-based, measurable,
and explainable. Do not begin with an AI/ML scheduler.

The scheduler should consider:

-   Task compatibility.
-   Device benchmark results.
-   Current CPU load.
-   Available memory and task memory estimate.
-   Expected task execution time.
-   Input bytes to upload.
-   Output bytes to download.
-   Measured transfer throughput and latency.
-   Queue and coordination overhead.
-   Phone battery and thermal state.
-   Whether the work unit is large enough to justify remote execution.

A useful cost model is:

``` text
Remote total cost =
    queue time
  + input transfer time
  + remote execution time
  + result transfer time
  + coordination overhead
```

Compare the estimated remote cost with local execution cost. If remote
execution is not beneficial for the selected objective, keep that work
on the PC.

### Initial scheduling modes

-   **Balanced:** distribute work to improve overall completion time
    when measurements justify it.
-   **PC Relief:** offload suitable work to reduce PC CPU usage, while
    clearly reporting any increase in total execution time.
-   **PC Only:** execute everything locally for baseline comparison.
-   **Manual:** let the user choose the allocation or device.

These modes can be introduced incrementally. Do not overcomplicate the
first scheduler.

### Task splitting

Start with independent data-parallel work units, such as batches of
images, text records, or tabular rows.

Do not initially attempt: - Arbitrary Python program splitting. -
Automatic analysis of arbitrary code to discover parallelism. -
Splitting neural network layers across the PC and phone. - Distributed
gradient synchronisation. - Transparent acceleration of every
application.

------------------------------------------------------------------------

## 8. Data and result transfer

Fast and reliable data movement matters because transfer overhead can
eliminate any compute benefit.

USB is supported, but it is **not an exclusive or defining
requirement**. Use a transport abstraction and measure the real
performance of available connections.

### Initial transports

-   Wi-Fi on the same local network.
-   USB connection using ADB/port forwarding as an initial
    implementation.
-   The same job and transfer protocol should work over either
    transport.

### Transfer requirements

-   Use binary streaming for file payloads; do not Base64-encode large
    files into JSON.
-   Keep control messages and bulk payload transfer logically separate.
-   Batch small files when this reduces overhead.
-   Stream large files instead of loading entire datasets into RAM.
-   Use chunking and safe retry/resume for interrupted transfers.
-   Verify files using SHA-256 or another suitable integrity check.
-   Use content hashes and a bounded cache to avoid retransmitting
    unchanged inputs.
-   Return only required outputs and metadata.
-   Apply backpressure and limits for payload size, storage, and
    concurrent transfers.
-   Compress only if measured end-to-end time improves.
-   Use temporary files and promote results only after integrity
    validation.
-   Track bytes, throughput, retries, transfer duration, and failures.

Measure application-level throughput on the actual devices. Do not infer
actual performance from a theoretical USB or Wi-Fi link rate.

------------------------------------------------------------------------

## 9. Interfaces

Both interfaces are required for the intended project.

### Management application

For the first release, the management application is a Windows desktop
application. Keep its business logic and communication protocol
well-separated so a future platform port is possible, but do not build a
Linux, macOS, or web management client in the current milestone.

Suggested screens:

1.  **Dashboard:** connected devices, current jobs, resource overview,
    and system status.
2.  **Devices:** connect/disconnect, pairing, device specifications,
    capabilities, and compatibility.
3.  **Workloads:** select task type, framework/handler, dataset, and
    parameters.
4.  **Scheduling:** allocation mode, eligible workers, estimated
    transfer/compute costs, and allocation explanation.
5.  **Jobs:** queue, progress, per-device status, cancellation, and
    errors.
6.  **Transfers:** active transfers, throughput, bytes sent/received,
    and retry status.
7.  **Benchmarks:** PC-only versus distributed results.
8.  **Settings:** connection, resource limits, cache, storage, and
    privacy controls.
9.  **Logs:** diagnostics and execution history.

### Worker interfaces

For the first release, provide only these interfaces:

-   Windows desktop management application.
-   Android worker application.

Do not implement Linux, macOS, iOS/iPadOS, server, VM, container, or
edge-device applications in the current release. Keep platform-specific
code behind adapters so these can be considered as later versions.

Suggested Android screens:

1.  **Connection:** pairing, PC connection status, and transport
    information.
2.  **Device profile:** CPU, RAM, OS, storage, and available runtimes.
3.  **Worker dashboard:** availability, current job, progress, and
    worker state.
4.  **Compatibility:** supported task handlers and reasons for
    unsupported tasks.
5.  **Resource monitoring:** CPU, memory, battery, charging, and thermal
    information where available.
6.  **Task history:** completed, failed, and cancelled tasks.
7.  **Settings:** resource budget, concurrency, battery policy, and
    disconnect controls.

The phone UI must make it clear when the phone is computing and allow
the user to stop or pause participation.

------------------------------------------------------------------------

## 10. Free-of-cost development policy

The project should be developed with **zero software licensing and
subscription expenditure**.

Prefer open-source tools and local execution. Do not introduce paid
cloud services, paid AI APIs, hosted databases, paid GPU instances, or
subscription-only development dependencies as requirements.

### Suggested stack

  -----------------------------------------------------------------------
  Area                    Preferred option        Notes
  ----------------------- ----------------------- -----------------------
  Windows UI              React + TypeScript      Desktop frontend

  Desktop shell           Tauri 2                 Open-source desktop
                                                  packaging

  Android UI              Kotlin + Jetpack        Native Android app
                          Compose                 

  PC compute engine       Python + FastAPI        Local orchestration/API

  Communication           HTTP + WebSocket        Control and status

  File transfer           Binary streaming over   Benchmark
                          TCP/HTTP                implementation

  USB                     ADB and port forwarding Initial wired option

  Database                SQLite                  Local persistence

  ML libraries on PC      PyTorch, scikit-learn,  Use as required
                          OpenCV                  

  Android inference       LiteRT or ONNX Runtime  Only after exact
                                                  compatibility testing

  Testing                 Pytest and Android      Automated verification
                          tests                   

  Version control         Git                     Local-first; GitHub
                                                  optional
  -----------------------------------------------------------------------

### Development tools

-   Visual Studio Code.
-   Android Studio.
-   Python.
-   Node.js and npm.
-   Rust toolchain for Tauri.
-   Android SDK and platform tools/ADB.
-   Git.

Use stable, mutually compatible versions and document the versions
actually tested. Do not add dependencies without a clear reason.

------------------------------------------------------------------------

## 11. Security and reliability

Even on a local network, do not expose an unrestricted remote execution
service.

-   Pair devices with explicit user approval.
-   Authenticate worker requests.
-   Validate all task schemas and parameters.
-   Accept only registered task IDs and versions.
-   Never expose arbitrary remote shell execution.
-   Never use `eval` or `exec` to execute received task payloads.
-   Validate file names and paths to prevent path traversal.
-   Apply payload, memory, concurrency, and timeout limits.
-   Use checksums to validate transfer integrity.
-   Handle disconnects, timeouts, retries, and duplicate submissions.
-   Support cancellation and safe worker shutdown.
-   Do not store secrets in source code or logs.

The first prototype should use a trusted local-network setup with
authentication and clear security boundaries. Document any limitations
before expanding beyond the local network.

------------------------------------------------------------------------

## 12. Performance evaluation

Performance measurement is a required project feature, not an optional
polish item.

Compare:

1.  PC-only execution.
2.  Phone-only execution where safe and compatible.
3.  PC + phone execution.
4.  PC Relief mode.
5.  Different transfer methods where available.

Record: - Workload and task-handler version. - Dataset and number of
samples. - Input and output byte counts. - Work-unit/batch size. -
Device capability profile. - Transport type. - Upload time. - Execution
time per device. - Download/result time. - Total wall-clock time. - CPU
utilisation and peak memory. - Transfer throughput and retries. - Output
correctness. - Phone battery/thermal behaviour where measurable.

Useful metrics:

``` text
Speedup = PC-only execution time / Distributed execution time

Transfer fraction = Total transfer time / Total distributed time

PC relief = Reduction in PC CPU time or measured utilisation
```

For heterogeneous devices, interpret parallel efficiency carefully.
Repeat tests and report medians and variability. A checksum verifies
file integrity, not the correctness of an ML result; validate outputs
separately.

The application should display a breakdown of transfer time, queue time,
execution time, and result collection time. Never report only a single
speedup number.

------------------------------------------------------------------------

## 13. Development roadmap

Build a complete vertical slice before expanding the feature set.

### Phase 0 --- Validate the environment

-   Verify Windows development environment.
-   Verify Android device and ADB connection.
-   Confirm Android runtime options.
-   Test Wi-Fi and USB connectivity.
-   Measure actual file transfer performance.
-   Record hardware and software versions.

### Phase 1 --- Basic connection and two interfaces

-   Create the Windows desktop shell.
-   Create the Android application shell.
-   Implement pairing and device identity.
-   Display connection status on both devices.
-   Exchange device capability information.

### Phase 2 --- Profiling and compatibility

-   Implement PC and Android profiling.
-   Define task-handler capability manifests.
-   Implement compatibility checks.
-   Display a compatibility report in the PC UI and worker status on
    Android.

### Phase 3 --- First distributed task

-   Implement one registered, deterministic preprocessing task.
-   Create independent work units.
-   Execute some units locally and others remotely.
-   Transfer inputs and outputs.
-   Validate and aggregate results.
-   Handle worker disconnects and task failures.

### Phase 4 --- Efficient transfer and scheduling

-   Add binary streaming.
-   Add chunking and checksums.
-   Add basic caching.
-   Measure transfer and compute costs.
-   Implement an explainable rule-based scheduler.
-   Add PC-only and distributed benchmarks.

### Phase 5 --- General ML demonstration

-   Add a computer-vision task.
-   Add a non-image task, such as text or tabular preprocessing.
-   Demonstrate the same orchestration protocol across both.
-   Add more framework adapters only when compatibility is proven.

### Later enhancements

-   More Android devices.
-   Advanced adaptive scheduling.
-   More ML runtimes and inference support.
-   Native Android foreground worker service improvements.
-   Better thermal-aware scheduling.
-   Hyperparameter experiment distribution.
-   Advanced monitoring and analytics.

------------------------------------------------------------------------

## 14. Explicit non-goals for the first version

Do not spend early development time on:

-   A general-purpose distributed OS.
-   Combining device RAM into one memory pool.
-   CUDA sharing or treating the Mali GPU as CUDA.
-   Transparent acceleration of arbitrary desktop applications.
-   Arbitrary remote Python or shell execution.
-   Full distributed neural-network training.
-   Multi-phone orchestration before one phone works reliably.
-   Cloud infrastructure or paid API integration.
-   AI-driven scheduling before collecting reliable benchmark data.
-   Elaborate dashboards before the end-to-end task workflow works.

------------------------------------------------------------------------

## 15. Future platform extensibility (not current release scope)

The current release is limited to Windows and Android. The architecture
should nevertheless avoid unnecessary platform lock-in, so future
versions can add other node types. Treat each participating device as a
**node** with a role, capability profile, supported transports, and
registered task handlers. This section is an architectural direction,
not a requirement to implement these platforms now.

### Platform support strategy

  --------------------------------------------------------------------------
  Platform/device class      Product direction       Initial status
  -------------------------- ----------------------- -----------------------
  Windows PC                 Coordinator and worker  First implementation

  Android phone/tablet       Worker with native UI   First implementation

  Linux PC/workstation       Worker and possible     Later agent
                             coordinator             

  macOS computer             Worker and possible     Later agent
                             coordinator             

  Windows/Linux/macOS server Headless worker and     Later agent
                             coordinator             

  Virtual machine/container  Isolated worker where   Later
                             resources are exposed   

  Raspberry Pi-class/ARM     Lightweight worker      Later
  edge device                                        

  iPhone/iPad                Restricted worker/UI    Research before
                             subject to iOS          commitment
                             execution policies      

  GPU/accelerator-equipped   Optional accelerated    Later, backend-specific
  nodes                      task handlers           
  --------------------------------------------------------------------------

### Required design rules

-   Define a versioned, platform-neutral node protocol and capability
    schema.
-   Use a node identity and role model; do not identify a node solely by
    its device type.
-   Keep coordinator and worker roles logically separable. A node may
    support one or both roles.
-   Keep task definitions independent of OS-specific paths, shells, and
    package managers.
-   Put platform-specific discovery, resource monitoring, service
    lifecycle, file access, and execution logic behind adapters.
-   Negotiate protocol and task-handler versions when nodes connect.
-   Treat each worker's supported task handlers as an explicit
    capability list.
-   Do not require every platform to support every task or ML framework.
-   Provide a headless agent for systems where a GUI is unnecessary or
    impractical.
-   Use transport abstraction so IP-based transports and
    platform-specific wired transports can share the same job protocol.
-   Implement platform support incrementally and maintain a tested
    compatibility matrix.

### Compatibility matrix

Maintain a project document or generated report listing, for each tested
platform and device: - OS and version. - CPU architecture. - Worker
agent version. - Supported task-handler IDs and versions. - Available ML
runtimes and tested versions. - GPU/accelerator backends tested. -
Available resource telemetry. - Supported connection transports. - Known
limitations and test status.

Use statuses such as **tested**, **partially tested**, **planned**, and
**unsupported**. Never advertise planned or untested platform support as
working.

------------------------------------------------------------------------

## 16. Instructions for Codex, Antigravity, and other AI coding assistants

This document is shared project context. Treat it as the product brief
and architectural baseline, not as proof that any feature has already
been implemented.

### Mandatory working rules

1.  **Inspect before changing.** Examine the repository, current branch,
    existing implementation, dependencies, tests, and documentation
    before editing.
2.  **Do not assume implementation status.** Distinguish proposed
    features from completed features. Verify using the codebase and
    tests.
3.  **Preserve architectural consistency.** Follow existing conventions
    unless there is a clear reason to change them.
4.  **Build incrementally.** Work in small, testable milestones. Prefer
    one end-to-end working feature over many incomplete modules.
5.  **Do not over-engineer.** Avoid premature microservices, Kubernetes,
    Hadoop, Spark, complex distributed frameworks, AI schedulers, and
    multi-device abstractions unless justified by a demonstrated
    requirement.
6.  **Keep the project free to develop.** Do not introduce paid services
    or paid API requirements.
7.  **Verify compatibility.** Never claim an Android package, ML
    runtime, model, or operation works without testing it on the target
    environment or documenting the unverified assumption.
8.  **Measure before optimising.** Benchmark actual transfer and
    execution time. Do not assume USB, Wi-Fi, compression, concurrency,
    or offloading is faster.
9.  **Protect the user's devices.** Use conservative memory, CPU,
    concurrency, battery, and thermal limits.
10. **Respect the current platform scope.** Build and test Windows and
    Android versions only. Do not start Linux, macOS, iOS, server, or
    other platform clients unless the user explicitly changes the scope.
    Keep shared protocols and core logic platform-neutral where practical.
11. **Use safe task execution.** Registered task handlers only; no
    arbitrary remote code execution.
12. **Test the full workflow.** Include transfer integrity, task
    correctness, failure handling, and PC-only versus distributed
    comparisons.
13. **Document decisions.** Record architecture decisions, dependencies,
    setup instructions, test commands, known limitations, and changes to
    the plan.
14. **Do not rewrite working components unnecessarily.** Make focused
    changes and preserve existing user work.
15. **Do not claim success without evidence.** Report commands run,
    tests passed/failed, and anything not tested.

### Required response format after each implementation task

At the end of each coding milestone, report:

-   What was inspected.
-   What was implemented.
-   Files created or changed.
-   Architecture or dependency decisions.
-   Commands and tests executed.
-   Test results.
-   What remains incomplete.
-   Risks or compatibility assumptions.
-   The recommended next milestone.

### When multiple AI assistants are used

-   Keep this file in the repository as shared project context.
-   Codex is the primary IDE and main development environment, owns the main
    implementation workflow, and is the source of truth for implementation
    status, architecture, integration, and final verification.
-   Antigravity is a secondary assistant for independent reviews, bug,
    security, and performance findings, alternative suggestions, or explicitly
    assigned isolated tasks. It must not overwrite or restructure Codex's
    implementation without approval.
-   Both assistants must inspect the latest repository state before working,
    avoid concurrent edits to the same files, and review Antigravity findings
    before integration. Codex performs the final integration and verification.
-   Use Git commits/branches to coordinate changes.
-   Do not let two assistants independently edit the same files at the
    same time.
-   Before making changes, each assistant must inspect the current
    repository state and recent commits.
-   Ask an assistant to work on a clearly bounded task with explicit
    files/modules and acceptance criteria.
-   Review all generated code and run tests before merging.
-   Update this file when a lasting project decision changes.
-   Record actual implementation status in a separate project progress
    log or README; do not turn this document into an inaccurate claim of
    completed work.

------------------------------------------------------------------------

## 17. Definition of a successful first release

The first release is successful when the Windows and Android versions work together and:

-   Both PC and Android applications launch and provide usable
    interfaces.
-   The phone can pair with the PC and show connection status.
-   The system collects useful hardware and runtime capability
    information.
-   A task compatibility report explains which device can run a task and
    why.
-   At least one independent workload is divided between PC and phone.
-   At least one computer-vision and one non-image preprocessing example
    use the shared task protocol.
-   Data and results transfer without corruption.
-   Interrupted jobs fail safely or recover without corrupting results.
-   The PC can execute the same task locally as a baseline.
-   The dashboard reports transfer time, execution time, total time, and
    resource usage.
-   The user can see whether distributed execution helped overall speed
    or reduced PC load.
-   The project can be developed and demonstrated without paid software
    services.

------------------------------------------------------------------------

## 18. Current product decisions at a glance

  Decision            Current direction
  ------------------- --------------------------------------------------------
  Product             PocketCompute
  Primary purpose     Collaborative ML and data-processing workloads
  Current platforms   Windows PC + Android phone only
  Future platforms    Architecturally extensible; not in first release
  Interfaces          Windows desktop app + Android worker app
  Architecture        Master--Worker, task-level parallelism
  Task allocation     Compatibility-aware, benchmark-informed
  Scheduling          Explainable rules first
  Connectivity        Wi-Fi and USB/ADB; benchmark both
  Transfer            Efficient binary streaming, chunking, integrity checks
  ML scope            General-purpose, multiple domains
  First workloads     CV preprocessing + non-image preprocessing
  Development cost    Zero software licensing/subscription cost
  Cloud requirement   None for the initial local prototype
  Advanced features   Deferred until MVP works

------------------------------------------------------------------------

## 19. First instruction to an AI coding assistant

When beginning work on this project:

1.  Read this entire document.
2.  Inspect the current repository and determine whether it is empty,
    partially scaffolded, or already implemented.
3.  Report the existing state and any conflicts with this specification.
4.  Propose a minimal, realistic implementation plan for the first
    vertical slice.
5.  Identify any technical risks specific to the actual Windows laptop
    and Android phone.
6.  Do not start a large implementation until the repository structure,
    runtime choices, and first milestone are clear.
7.  Once implementation begins, work incrementally and keep this
    document and the project progress log accurate.

**The immediate target is a small but complete PC-to-phone collaborative
processing application with two interfaces, capability checks,
compatibility-aware task allocation, efficient transfer, and measurable
results.**

------------------------------------------------------------------------

## 20. Milestone 1 implementation note

The current Milestone 1 backend foundation implements Pydantic v2 protocol
models, explicit coordinator-approved pairing with a worker-only one-time claim,
hashed expiring credentials, session expiry/revocation/unpairing and re-pairing,
SQLite persistence with WAL and bounded connection lifetimes, authenticated node
profiles and heartbeats, typed WebSocket connection/heartbeat envelopes, and
temporary-database verification. Scheduling, task execution, bulk transfer,
Windows UI, Android UI, and result aggregation remain unimplemented. This note
records implementation status only and does not turn planned features into
completed features.

------------------------------------------------------------------------

## 21. Performance-first desktop architecture addendum (ADR-010)

This addendum records accepted architectural direction for the future Windows
desktop application and cross-runtime boundaries. It does **not** claim that the
Windows desktop application, Rust infrastructure, scheduler, or transfer engine
are implemented yet.

### Preferred technology direction

-   **Windows desktop shell & native layer:** Tauri 2 + Rust (native Windows
    integration, system monitoring, USB/ADB integration, bounded-memory
    file-transfer infrastructure, process lifecycle management, background
    native operations).
-   **Desktop frontend:** React + TypeScript + Vite + Tailwind CSS + Zustand,
    with **uPlot** as a lightweight telemetry charting option (dashboard, device
    management, workload visualization, telemetry, transfer progress).
-   **Coordinator & orchestration:** Python 3.15.2 + FastAPI + SQLite
    (authoritative distributed scheduler, compatibility checks, ML integration
    and execution coordination, task management, result aggregation, worker
    communication).
-   **Android worker:** Kotlin + Jetpack Compose (CPU-first device profiling,
    pairing and connection management, Android-side task execution).
-   **Communication:** REST and WebSockets.

### Performance priorities

1.  Lightweight application.
2.  Low idle CPU and RAM consumption.
3.  Fast and efficient file transfers.
4.  Low-latency communication.
5.  Efficient memory utilization.
6.  Minimal background resource consumption.
7.  Responsive user interface.
8.  Scalable heterogeneous device support.

### Constraints

-   Python remains the authoritative distributed scheduler.
-   Avoid duplicate functionality between Rust and Python (reconcile existing
    `services/coordinator/adb.py` ownership before building Rust USB/ADB logic).
-   Do not move ML execution into the frontend.
-   Keep the Python coordinator independently managed initially.
-   Prefer event-driven communication over unnecessary polling.
-   Use bounded-memory streaming for large file transfers.
-   Preserve existing security, pairing, registered-task execution, and
    no-arbitrary-code-execution rules.
-   Avoid unnecessary dependencies and background processes.
-   Preserve the platform-neutral Master--Worker architecture.

### Proposed performance targets (unverified; not measured results)

-   Idle desktop CPU: below 1--2%.
-   Idle desktop memory: below 150 MB.
-   UI interaction latency: below 100 ms.
-   Near-zero unnecessary background CPU activity.
-   Bounded-memory file transfers.

Future benchmarks must measure the **complete application** end-to-end, not just
individual components. See `DECISIONS.md` (ADR-010) for rationale and open items
requiring future investigation.
