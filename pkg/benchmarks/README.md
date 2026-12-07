# Warm session latency measurement

This directory holds measurements run by hand against a live stack, not tests.
`warm_session_latency.py` measures how much worker tracing adds to
immediate same-container follow-up calls. The worker releases the container
before it collects executor telemetry, so a follow-up waits only for the
previous call's release. It drives the SDK's internal
`GrpcTransport` directly, so `make pkg-lint` and `make pkg-type` check it
against the current internals.

Use this runbook on an authorized, exclusive Linux amd64 gVisor host. Do not
reconfigure a shared stack. Keep the client, worker, router, load, CPU policy,
network path, worker flavor, worker image, generation, catalogue and pinned
checkpoint constant. Use one eligible worker. Record the source revision,
image IDs, generation/manifest hash, checkpoint, host, run order and sink.

## Set tracing modes

Use the authorized deployment's opt-in trace configuration. Set these effective
values on **both router and worker**, recreating the processes between modes.
Keep the same reachable OTLP/gRPC sink and endpoint configuration throughout.
Set `OTEL_TRACES_SAMPLER=parentbased_traceidratio` throughout; where Compose
maps `READIE_TRACE_SAMPLE_RATIO` to `OTEL_TRACES_SAMPLER_ARG`, set the former
in the Compose invocation. Check the rendered environment before restarting.

| Mode | `OTEL_SDK_DISABLED` | `OTEL_TRACES_EXPORTER` | `READIE_TRACE_SAMPLE_RATIO` / `OTEL_TRACES_SAMPLER_ARG` |
| --- | --- | --- | --- |
| Disabled | `true` | `none` | `0` |
| Enabled, unsampled | `false` | `otlp` | `0` |
| Enabled, sampled | `false` | `otlp` | `1` |

The ratio-zero mode leaves the exporter configured. Confirm that sampled
requests produce worker `executor execution` spans with
`readie.telemetry.source=executor_report` at the sink and have no unexpected
trailer drops; confirm that execution spans from the unsampled and disabled
runs are absent. Check this using the CSV request IDs, not merely service
presence at the sink. Use identical logging settings (`LOG_FORMAT=json` and
`LOG_LEVEL=info` on the worker are sufficient for the time markers below).

## Run each mode

Wait for worker registration and health after changing modes. From the
repository root run the following, replacing the shell variables with the
values for the approved deployment. Omit `--plaintext` for a TLS endpoint.
Keep the sink logs, worker and router logs, and raw CSV for each run separately.

```sh
uv run --project pkg --locked --python 3.12 python \
  pkg/benchmarks/warm_session_latency.py \
  --router "$ROUTER" --plaintext --mode "$MODE" \
  --generation "$GENERATION" --checkpoint-id "$CHECKPOINT" \
  --batches 3 --calls 1000 > "$MODE.csv" 2> "$MODE.summary"
```

The transport consumes successful RPC status before starting the next call.
Client reports are off and the payload is pre-serialized. Each batch uses a new
session: one excluded initial call, ten excluded warmups and then 1,000 immediate
follow-ups without a sleep. The script records the initial RPC separately. A
follow-up enters the warm statistics only when the response carries the same
non-empty worker and container IDs as the **immediately preceding successful
call**, with no intervening failure. Check `same_id`, non-reuse and failure
counts; investigate changed placement or workload errors instead of treating
those rows as warm samples. Capture `client_gap_ns` as a check on client-side
dispatch overhead. Repeat in a different mode order if drift or load changes
might affect the result; do not leave extra live sessions occupying worker
slots between runs.

## Correlate and report

- Join the CSV request IDs to worker JSON `execution completed`, `execution
  requested`, and `container resumed` messages. Match the prior call's first
  `container idle` after `execution completed` by worker and container ID,
  before the next `container resumed`. For each mode record `idle.time -
  completed.time` and, for same-ID immediate follow-ups, `resumed.time -
  requested.time`. Report the matching sample counts, missing or ambiguous
  matches and distributions alongside the RPC results. The first interval is
  an all-modes post-result release **proxy**: it includes the container release
  but not response completion or trailer collection, which happen after release.
  The idle log precedes the READY report, so it does not measure finalizer exit.
  The second interval includes both any wait for the prior release and the
  runtime resume. Neither measures trailer time.
- In the sampled mode, also join the `container release` span to its prior
  `execution attempt` parent (request ID). Record its duration and the
  same-worker interval from the preceding execution server span's end to
  release end. This endpoint includes the READY report. The server span ends
  before gRPC `stats.End`; this interval is an estimate around finalization,
  not an exact measurement from `ResponseDone` to finalizer exit. The current
  production signals do not expose both exact boundaries in all modes. Do not
  subtract timestamps across different hosts or treat the proxy as a measured
  finalization span in disabled/unsampled runs.
- Report per-batch and pooled same-ID sample counts, initial RPC latency,
  follow-up p50/p95/p99 and absolute deltas versus the disabled baseline
  (mode percentile minus disabled percentile). Use nearest-rank quantiles
  over same-ID samples, not the average of batch quantiles. Gather more
  samples if non-reuse or failures leave too few to report a useful p99.
- Keep the stalled-trailer and collector-saturation results separate from the
  real gVisor distributions. The [trailer read deadline](../../docs/docs/architecture/executor-protocol.md#telemetry-trailer)
  bounds only the read; server-side response completion, span reconstruction
  and container release are separate. Ask the reviewer to compare the p95/p99 delta and the
  stalled-read trade-off with the warm-session target. Without that target or
  live results, acceptance is pending.
