"""Measure warm RPCs against an already running, authorized Readie stack.

The script drives ``GrpcTransport`` directly, so it imports SDK internals: it
sends a pre-serialized payload with client reports off and reads the worker and
container IDs from each outcome. ``make pkg-type`` checks those imports. See
``README.md`` in this directory for the procedure.
"""

from __future__ import annotations

import argparse
import csv
import math
import sys
from contextlib import redirect_stdout
from time import perf_counter_ns
from typing import TYPE_CHECKING
from uuid import uuid4

from readie import Settings
from readie._compat import check_python_version
from readie.codec import CloudpickleCodec
from readie.errors import ReadieError
from readie.protocol import CallRef, unwrap_envelope
from readie.transport import GrpcTransport

if TYPE_CHECKING:
    from readie.protocol import Outcome

WARMUPS = 10

# RPC duration, gap since the previous call ended, outcome, error class name.
_Observation = tuple[int, "int | None", "Outcome | None", str]


def workload() -> int:
    """Return a constant, so the measured time is the RPC and not the work."""
    return 1


def summarize(scope: str, durations: list[int]) -> None:
    """Print nearest-rank percentiles in milliseconds to stderr."""
    ordered = sorted(durations)
    percentiles = {
        f"p{q}": round(ordered[math.ceil(len(ordered) * q / 100) - 1] / 1e6, 3)
        for q, minimum in ((50, 1), (95, 100), (99, 1000))
        if len(ordered) >= minimum
    }
    print(f"{scope}: n={len(ordered)}, ms={percentiles}", file=sys.stderr)


def main() -> None:
    """Run the measurement and write one CSV row per call to stdout."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--router", required=True, help="Authorized host:port")
    parser.add_argument("--plaintext", action="store_true", help="Use a local plaintext endpoint")
    parser.add_argument("--mode", choices=("disabled", "unsampled", "sampled"), required=True)
    parser.add_argument("--generation", required=True, help="Pinned generation label for the CSV")
    parser.add_argument("--checkpoint-id", required=True)
    parser.add_argument("--batches", type=int, default=3)
    parser.add_argument("--calls", type=int, default=1000, help="Measured follow-ups per batch")
    args = parser.parse_args()
    if args.batches < 1 or args.calls < 1:
        parser.error("batches and calls must be positive")

    check_python_version()
    codec = CloudpickleCodec()
    with redirect_stdout(sys.stderr):
        payload = codec.encode_call(workload, (), {})
    transport = GrpcTransport(
        Settings(
            router_uri=args.router, tls=not args.plaintext, client_reports=False, stream_logs=False
        )
    )
    writer = csv.writer(sys.stdout)
    writer.writerow(
        (
            "mode",
            "generation",
            "checkpoint_id",
            "batch",
            "sequence",
            "phase",
            "request_id",
            "session_id",
            "worker_id",
            "container_id",
            "same_id",
            "rpc_ns",
            "client_gap_ns",
            "error",
        )
    )
    warm_durations: list[int] = []
    try:
        for batch in range(1, args.batches + 1):
            session = f"warm-latency-{uuid4().hex}"
            refs = [CallRef(f"{session}-{i}", session) for i in range(1 + WARMUPS + args.calls)]
            observations: list[_Observation] = []
            end: int | None = None
            for ref in refs:
                start = perf_counter_ns()
                gap = None if end is None else start - end
                try:
                    result = transport.execute(
                        ref,
                        payload,
                        (),
                        (),
                        timeout=30,
                        on_log=None,
                        checkpoint_id=args.checkpoint_id,
                    )
                except ReadieError as exc:
                    end = perf_counter_ns()
                    observations.append((end - start, gap, None, type(exc).__name__))
                else:
                    end = perf_counter_ns()
                    observations.append((end - start, gap, result, ""))

            previous: tuple[str, str] | None = None
            initial: list[int] = []
            follow_ups: list[int] = []
            non_reuse = failures = 0
            for i, (ref, (duration, gap, outcome, failure)) in enumerate(
                zip(refs, observations, strict=True)
            ):
                error = failure
                phase = "initial" if i == 0 else "warmup" if i <= WARMUPS else "followup"
                worker = container = ""
                if outcome is not None:
                    worker = outcome.attribution.worker_id
                    container = outcome.attribution.container_id
                    try:
                        if unwrap_envelope(codec.decode_result(outcome.payload), outcome) != 1:
                            error = "UnexpectedResult"
                    except ReadieError as exc:
                        error = type(exc).__name__
                current = (worker, container) if worker and container and not error else None
                same_id = current is not None and current == previous
                previous = current
                writer.writerow(
                    (
                        args.mode,
                        args.generation,
                        args.checkpoint_id,
                        batch,
                        i,
                        phase,
                        ref.request_id,
                        session,
                        worker,
                        container,
                        int(same_id),
                        duration,
                        gap,
                        error,
                    )
                )
                if phase == "initial" and not error:
                    initial.append(duration)
                if phase == "followup":
                    if error:
                        failures += 1
                    elif same_id:
                        follow_ups.append(duration)
                    else:
                        non_reuse += 1
            summarize(f"{args.mode} batch {batch} initial", initial)
            summarize(f"{args.mode} batch {batch} same-ID follow-up", follow_ups)
            print(
                f"non-reuse={non_reuse}, failures={failures}, attempted={args.calls}",
                file=sys.stderr,
            )
            warm_durations.extend(follow_ups)
            sys.stdout.flush()
    finally:
        transport.close()
    summarize(f"{args.mode} pooled same-ID follow-up", warm_durations)


if __name__ == "__main__":
    main()
