# readie-executor

The executor is the program that runs inside every checkpoint-restore sandbox.
In capture mode, it pre-imports a planned set of modules and triggers the gVisor
checkpoint. It then serves execution requests from the worker over a unix socket:
it unpickles a call, runs it, and pickles the result back.

For the protocol specification on the documentation site, see
[Executor wire protocol](https://readie.org/docs/architecture/executor-protocol).
For the procedure to change the protocol, see
[Changing the executor protocol](https://readie.org/docs/contributing/changing-executor-protocol).

```sh
make install   # sync the virtualenv from the lockfile
make test      # framing and server tests over socketpair()
make lint type # ruff + mypy --strict
make help      # list every target
```

## Startup order

The order of startup is part of the design. A checkpoint freezes the process
part-way through startup, so each step must run before or after that point for a
specific reason.

```
capture mode only:
  preimport READIE_PREIMPORT       →  the reason a checkpoint is worth taking
  write to /proc/gvisor/checkpoint →  trigger gVisor checkpoint internally

after a restore:
  re-read the environment given to the new sandbox

measure mode only: exit

bind $EXECUTOR_DIR/executor.sock
accept, serve, repeat
```

The executor binds the socket after the checkpoint. A socket bound earlier would
be part of the checkpoint image, and a restored sandbox would hold a socket
attached to a worker that no longer exists.

An ordinary worker does not enable capture mode. Its sandbox log contains
executor diagnostics, called-function output, and errors. The result envelope
contains captured function output rather than executor diagnostics. If
`EXECUTOR_DIR` is unset, the executor exits with code 2.

## Wire protocol

The protocol is at version 3. The worker dials, and the executor is the server.

```
message:   ([8-byte big-endian length][chunk])* [8 zero bytes]

request:   one message, the cloudpickle of {func, args, kwargs}
response:  one message, the cloudpickle of a result envelope
           one message, bounded JSON telemetry (worker-only)

envelope = {"ok": True,  "value": <return value>, "output": [str, ...]}
         | {"ok": False, "exc_type": str, "message": str, "traceback": str,
            "output": [str, ...]}
```

The executor does not install packages. The router validates a request's
packages and the worker installs them in the sandbox, with `uv pip install`,
before it sends the request, so the call finds them already importable. A
`packages` key in the pickle from an older client is ignored. `output` holds
text captured from the function's stdout and stderr.

A sender splits a message into chunks so that it can stream without knowing the
total size. The worker relays request bytes directly from a gRPC stream and
learns the length only when that stream ends. A single length prefix would force
the worker to buffer the entire payload, which can be hundreds of megabytes, only
to count it. Receivers check the limits before allocating memory: a chunk is at
most 64 MiB and a message is at most 4 GiB.

The Go counterpart is `worker/internal/executor`. The two are separate
implementations of one format. The fixture `tests/data/frames.golden.json` is
generated here and decoded there, so the implementations cannot drift apart
silently. To regenerate the fixture, run:

```sh
uv run python tests/generate_golden.py
```

`protocol.py` is pure. It operates on a two-method `Reader`/`Writer` seam and
opens nothing, so every framing case is a unit test with no socket. The cases
include a frame delivered one byte at a time, a stream that ends mid-body, and a
length prefix large enough to exhaust memory.

### Post-result telemetry

After sending the complete result, the executor sends a bounded JSON timing
message. It contains `start_time_unix_ns`, monotonic `duration_ns`, an
`outcome`, and an ordered list of `phases`. Each phase has `phase`, `start_offset_ns`,
`duration_ns`, and `outcome`. The executor emits `receive`, `decode`, `dns`,
`invoke`, `serialize`, and `send`; phases not reached are absent. The worker still
recognizes `install` in a trailer, but installation now happens before the
executor receives the request.
Outcomes are `success` or `<phase>_error`. A serialization fallback remains a
`serialize_error` even when its failure envelope travels successfully.

Timing state starts after restore, separately for each request. JSON encoding
starts after the executor sends the result terminator. The executor bounds the
socket write so a stalled reader cannot hold the session open indefinitely. Telemetry contains no exception text, results, output,
arguments, package specifications, or caller-supplied span names.

The worker releases the container before it collects this second message. For
recorded, sampled attempts, it then waits (bounded by `ReleaseTimeout`) for its local
gRPC end notification, reconstructs executor spans under the original worker
attempt, and closes the socket. With tracing
disabled or the attempt unsampled, it closes the socket without reading the
trailer or acquiring a collector slot; the executor tolerates a failed trailer
write. Failed or missing telemetry does not change the result. The executor has
no OpenTelemetry dependency and does not contact the collector. See the
[telemetry trailer contract](../docs/docs/architecture/executor-protocol.md#telemetry-trailer)
for size, phase and deadline limits.

### Failed calls

An envelope with `ok: False` is deliberately not a worker failure. The sandbox
ran, the interpreter is healthy, and the container remains reusable. The worker
therefore reports success and keeps the container for reuse. Only the client
turns the envelope into a `RemoteExecutionError`, which carries the traceback
from the process that raised.

If the envelope itself cannot be pickled, for example because the return value is
not picklable, the executor sends an `ok: False` envelope that describes the
problem.

### Version check

A generation records `executor_protocol` in its manifest. A worker refuses a
generation whose version it does not implement, instead of dialing an executor
that never sends a terminator the worker recognizes. A manifest without the field
counts as version 1.

Version 2 introduced chunk framing and failure envelopes. Version 3 adds the
worker-only telemetry message. There is no runtime version negotiation: rebuild
the generation and deploy it with its matching worker.

Version 1 used a literal `EOF` and a connection close. It could not distinguish
a short message from a truncated one, and a function that raised sent nothing
back. Version 2 fixes both.

## Configuration

| Variable | Description |
| --- | --- |
| `EXECUTOR_DIR` | Required. Directory in which to bind the socket. The sandbox spec sets it. |
| `READIE_PREIMPORT` | Comma-separated modules to import before the checkpoint. |
| `EXECUTOR_MODE` | `capture` enables the offline pre-import and the checkpoint trigger. `measure` restores and then exits without starting the server. Unset, `sandbox`, or any unrecognized value selects ordinary serving, which is the default for workers. |
| `EXECUTOR_CHUNK_SIZE` | Read/write granularity. Default 1 MiB. |
| `EXECUTOR_SOCKET_NAME` | Socket file name. Default `executor.sock`. |

The executor serves one connection at a time, because a sandbox contains one
interpreter and runs one call at a time.

In capture mode, a module that fails to import is reported on stderr and the
exception propagates, so the pre-import stops at the first failure and the
executor does not reach the checkpoint.

## Trust

The executor runs arbitrary code by design; that is its entire job. Containment
comes from gVisor and from a shared rootfs that is never written, because each
sandbox gets an in-memory overlay.

The worker's `SANDBOX_NETWORK` setting defaults to `sandbox`, which gives the
sandbox a routed network. Set it to `none` for network isolation. For the
deployment posture, see [SECURITY.md](../SECURITY.md).
