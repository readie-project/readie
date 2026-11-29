---
title: Request lifecycle
sidebar_position: 2
description: The path of one remote function call from the client through the router, worker, and executor, and back.
---

A call to a `@remote` function passes through five components. The client packs the function and its arguments and streams them to a router. The router selects a worker. The worker obtains a sandbox, usually by restoring a checkpoint, and hands the payload to a small Python program inside it. The result returns along the same path, and the client unpacks it and returns it as if the function had run locally.

## Sequence

```mermaid
sequenceDiagram
    participant C as Client
    participant N as nginx
    participant R as Router
    participant W as Worker
    participant E as Executor
    C->>N: config message, then payload chunks
    N->>R: same stream
    R->>R: wait for session turn, place call
    R->>W: header, then payload chunks
    W->>W: get container, report busy
    W->>E: connect over unix socket
    W->>W: install requested packages in sandbox
    W->>E: framed request
    E->>E: run function
    E-->>W: framed result envelope, then telemetry trailer
    W-->>R: payload chunks
    R-->>C: payload chunks
    W-->>R: finish execution stream
    R-->>C: finish execution stream
    C->>C: unpickle envelope, return value or raise
    W->>W: read telemetry, reconstruct spans, release container
```

## 1. Client packs the call

When a decorated function is called, the `readie` client (`pkg/`) performs these actions:

- Creates a request ID (`req-` plus a random hex string). If the call uses a [session](/docs/concepts/sessions), the client also sends the session ID. Without a session, the ID is empty and the router does no session bookkeeping for the call.
- Serializes the function, arguments, and keyword arguments with cloudpickle. For this reason the function must be picklable, and the client Python version must match the sandbox version (3.12).
- Reads the source of the function to list the top-level modules that it uses. These modules are hints for [checkpoint selection](/docs/concepts/checkpoints).
- Opens one bidirectional gRPC stream, `ProxyService.RequestExecution`, over TLS by default. If `READIE_AUTH_TOKEN` is set, the client sends it as a bearer token.

The first message on the stream carries only the **config**: import hints, memory and GPU-memory budgets, whether the call needs a GPU, whether to skip checkpoints, the `packages=` list, and the pinned `checkpoint_id` if the function sets one. Every later message carries a **payload chunk** of up to 1 MiB. A message never carries both config and payload.

Blocking calls use a blocking channel, and `.aio()` calls use an async channel. The protocol is identical.

## 2. nginx forwards the stream

NGINX passes execution HTTP/2 streams to `router:50051`. The separate completion-report RPC has tighter body, rate, and timeout limits than execution.

## 3. Router places the call

`ProxyService` in the router (`grpcserver/proxy_service.py`) performs these steps:

1. Reads the first message. The message must be a config message with a request ID, or the call fails with `INVALID_ARGUMENT`.
2. If the call has a session ID, waits for the turn of that session. Only one call per session runs at a time.
3. Converts the config into a demand. A missing memory budget becomes the router default (1 GiB). A call is a GPU call if the config says so or if any GPU memory budget is set. The router also validates and dedupes the `packages=` list, and rejects the call with `INVALID_ARGUMENT` if an entry is not a valid requirement.
4. Runs [placement](/docs/architecture/placement), which returns a worker, optionally a container to reuse, a checkpoint ID, and the packages that the worker still has to install.
5. Opens a stream to the chosen worker with a deadline of `EXECUTION_TIMEOUT` (one hour by default).

## 4. Router relays both directions

Two tasks run concurrently. The first copies the payload chunks of the client to the worker. Its first message to the worker is a header that carries the request, session, worker, container, and checkpoint IDs, the budgets, the import hints, and the packages to install, with an empty payload. Each client chunk follows. The second task copies the answers of the worker back to the client.

On the first answer, the router learns which container ran the call and records it for the session. If the client disconnects, the router cancels the worker call. When the call ends, the router always releases its reservation.

## 5. Worker acquires a container

`ExecutionService` in the worker (`worker/internal/grpcserver`, `execution`) performs these steps:

1. Reads the first message and builds the request.
2. Acquires a container. If the router named a container, the worker resumes it by re-applying its memory limit. Otherwise, the worker creates a new sandbox and starts it from the named checkpoint. If the checkpoint is empty, is missing, or fails to restore, the worker cold-starts the sandbox and records that no checkpoint was used. See [Container lifecycle](/docs/architecture/container-lifecycle).
3. Reports the container as busy to the router.
4. Connects to the unix socket of the executor. While the sandbox starts, the worker retries for up to 60 seconds (`DIAL_TOTAL_TIMEOUT`). A connection that is accepted shows that the sandbox is running.
5. If the request names packages, runs `uv pip install` for them inside the sandbox, into the Python that the executor runs, after it bootstraps DNS, and streams the installer output to the client as logs. This happens after the connection and before the worker sends any of the request, so the connection waits, idle, until the install ends. A failed install ends the request with `FAILED_PRECONDITION`, closes the connection, and leaves the container reusable.

## 6. Executor runs the function

The worker streams the request to the executor in length-prefixed frames, without waiting for the whole payload to arrive. See [Executor protocol](/docs/architecture/executor-protocol). The executor performs these steps:

1. Unpickles the call.
2. Ensures that DNS works inside the sandbox.
3. Runs the function with stdout and stderr captured.
4. Sends back a **result envelope**: `ok` and the value, or the exception type, message, and traceback.

An exception inside the function is data in the envelope and not a failure of the worker. The container stays healthy and reusable.

## 7. Result returns

The worker streams the envelope back in chunks. Each message repeats the request, session, worker, container, and checkpoint IDs and is marked successful. The router forwards the messages. The client collects the chunks and unpickles the envelope. It then either returns the value or raises `RemoteExecutionError` with the remote traceback.

Errors from the router (no capacity, session busy, session expired, deadline) arrive as gRPC status codes and become the matching client exception. See [Errors](/docs/guides/errors).

## Output and logs

The executor captures the stdout and stderr of the function and returns them inside the result envelope. After the call finishes, the client prints them to stderr, unless `stream_logs` is off. They are not shown line by line while the function runs. The worker uses separate `logs` messages to stream package installation output.

## 8. Cleanup

After gRPC finishes, the worker reads the executor's second response message, a bounded JSON timing trailer, only for recorded, sampled attempts. It reconstructs executor spans in the background. With tracing disabled or the attempt unsampled, it skips collector admission and trailer reading. This collection never delays completion of the current client RPC. The worker then closes the executor socket and releases the container. If the call had a session and succeeded, the container stays running and is marked ready for the next call. Otherwise, the worker destroys the container. In both cases, the router closes its lease on the call.

## Executor telemetry

The executor records fixed phases for request reception, call decoding, DNS setup,
invocation, serialization, and result transmission. The worker installs packages
before sending the request, outside the executor's timings. The worker reconstructs an `executor execution` span and phase children under the
ended worker attempt, using the reported wall-clock anchor and monotonic offsets.
Spans carry `readie.telemetry.source=executor_report` and contain no user payload,
output, package specifications, or exception text. The executor does not connect
to the collector.

The trailer has fixed size, phase and read-deadline limits, listed in the executor protocol page.
Collection saturation or invalid, absent, or stalled telemetry drops observations
without changing the result or triggering a retry. An immediate call reusing the
same container waits for its previous finalization; other containers proceed
independently. See [Executor protocol](/docs/architecture/executor-protocol#telemetry-trailer)
for the schema and validation rules.

## Client completion reports

A completion report is an optional message in which the client submits its own timings for a call. Clients opt in with `client_reports=True`, and the router then adds the report flow to the call.

1. **Grant.** After authentication and header validation, the router offers a random per-execution token in the initial response metadata. If the capability store is full or disabled, the router omits the token and the execution continues.
2. **Record.** The client measures wall-clock endpoints and a monotonic duration around serialization, execution, result decoding, and output callbacks.
3. **Submit.** A bounded background worker sends the token, timings, and outcome enums to `ProxyService/SubmitClientReport`.
4. **Reconstruct.** For a valid report, the router creates an INTERNAL `client.reported_e2e` child of the execution root, using the saved `SpanContext`. The child carries `readie.telemetry.source=client_report`.

The router starts every execution trace with a new root, ignores public trace metadata, and propagates only its own context to workers. The child span uses the reported start and the monotonic duration, so it can extend past its parent. Identical retries emit no additional span.

Reports are best-effort and can be lost. See [Client telemetry](/docs/architecture/security-model#client-telemetry) for the limits and trust model.

## Failure modes

| Where | Symptom |
| --- | --- |
| Router has no ready worker | `UNAVAILABLE`, the client raises `ClusterUnavailableError` |
| Every worker is full, or the session is busy | `RESOURCE_EXHAUSTED` |
| Session's container was destroyed | `NOT_FOUND`, the client raises `SessionExpiredError` |
| Deadline passes | `DEADLINE_EXCEEDED`, the client raises `RemoteTimeoutError` |
| The worker cannot finish (executor never answers, connection lost, container cannot be created) | The worker's status code is passed through: `DEADLINE_EXCEEDED`, `UNAVAILABLE` or `RESOURCE_EXHAUSTED` |

## What's next

- [Placement](/docs/architecture/placement): how the router selects the worker, container, and checkpoint.
- [Container lifecycle](/docs/architecture/container-lifecycle): the states of a container inside the worker.
- [Troubleshoot the stack](/docs/contributing/troubleshoot-the-stack): diagnose failures along this path.
