---
title: View traces in Grafana
sidebar_position: 13
description: Enable trace and metric export for the Compose stack and verify Readie telemetry in Grafana.
---

A trace shows how the router and worker handle a Readie call. Metrics measure request reliability, latency and worker load independently of trace sampling. The Compose stack runs without telemetry export. Add `docker-compose.observability.yml` to export both signals to Grafana through a private collector.

## Prerequisites

- The prerequisites from [Run the stack locally](/docs/contributing/run-the-stack#prerequisites), including an amd64 Linux gVisor host and a matching CPU generation and worker base image.
- `uv` for the Python 3.12 client example.
- Access to a Grafana stack with an OTLP endpoint, a traces data source and a Prometheus metrics data source.

## Enable export

1. Set the Grafana OTLP endpoint and Authorization header in the repository root `.env`. Replace the example values with the connection details for your Grafana stack. Keep the file out of version control.

   ```bash
   GRAFANA_OTLP_ENDPOINT="https://otlp.example.com/otlp"
   GRAFANA_OTLP_AUTH="Basic REPLACE_WITH_BASE64_CREDENTIALS"
   ```

   The Authorization value is `Basic` followed by the base64 encoding of `<instance_id>:<token>`, where the instance ID and the `glc_` access-policy token come from Grafana's OpenTelemetry connection details. Grant the token `traces:write` and `metrics:write` when exporting both signals. Build the encoded value with:

   ```bash
   printf '%s' '<instance_id>:<token>' | base64 -w0
   ```

   Only `telemetry-agent` receives these values. It reads `otel-collector-config.yaml`, accepts OTLP/gRPC from the router and workers on the private Compose network, and sends both signals to Grafana over OTLP/HTTP. Traces also go to the debug exporter. Compose publishes no collector port.

   Use the default sampling settings for this check. If you changed them, set `READIE_TRACE_SAMPLE_RATIO=1.0` and remove any `OTEL_SDK_DISABLED=true` or `OTEL_TRACES_EXPORTER=none` override. See the [OpenTelemetry configuration reference](/docs/contributing/configuration-reference#opentelemetry).

2. From the repository root, start the local stack with the observability override. Compose adds the collector and starts the router and workers with their exporter settings. If the stack is already running, the same command recreates the router and workers.

   ```bash
   make run-local-instrumented
   ```

   The target runs `docker compose` with `docker-compose.yml`, `docker-compose.local.yml` and `docker-compose.observability.yml`, in that order. The observability override must come last.

   For production, complete [Deploy with TLS](/docs/contributing/deploy-with-tls) first. `make run-prod-instrumented` runs the production files without the authentication override. With the override present, append `docker-compose.observability.yml` to the production file list:

   ```bash
   docker compose \
     -f docker-compose.yml \
     -f docker-compose.prod.yml \
     -f docker-compose.auth.yml \
     -f docker-compose.observability.yml \
     up -d --build
   ```

## Make a call and find its trace

1. From the repository root, run this Python 3.12 example against local plaintext gRPC. It sends a call through the local NGINX proxy to the router. A health check does not create the execution span.

   ```bash
   env -u READIE_TLS_CA -u READIE_AUTH_TOKEN uv run --project pkg --locked --python 3.12 python - <<'PY'
   from readie import Client, Settings, remote

   with Client(Settings(router_uri="127.0.0.1:50051", tls=False)) as client:
       @remote(client=client)
       def add(a, b):
           return a + b

       print(add(20, 22))
   PY
   ```

   The final output line is the result:

   ```text
   42
   ```

   On a production stack, use the deployment's TLS hostname and bearer token instead of the local plaintext settings.

2. Open **Explore** in Grafana, select the traces data source, and search the time range of the call. For a Tempo data source, use this TraceQL query:

   ```text
   { resource.service.name = "readie-router" && span:name = "ProxyService/RequestExecution" }
   ```

   Open a matching trace to see the router span and related worker spans. If the trace does not appear yet, allow time for export batching and refresh the search.

## Verify metrics

Run several calls over at least two metric export intervals, then select the Prometheus data source in **Explore**. Metrics are cumulative and export every 60 seconds unless you change the interval. They do not require Tempo span metrics or client completion reports. Changing trace sampling does not change the counts or which calls contribute to the histograms.

| OTLP instrument | Labels and measurement |
| --- | --- |
| `readie.requests` | Completed router execution RPCs. `outcome` is `success`, `invalid`, `cancelled` or `error`. Only `invalid` and `error` carry a `reason`. A user exception delivered as a result is a successful RPC. |
| `readie.request.duration` | Seconds spent in the router RPC handler, labelled only by `outcome`. |
| `readie.sandbox.ready.duration` | Seconds from acquisition through executor connection, one observation per attempt that connects. `startup_type` is `warm`, `restore` or `cold`; a restore that falls back is `cold`. `flavor` is `cpu` or `gpu`. |
| `readie.worker.memory.capacity` | Configured schedulable memory in bytes, by `flavor`. |
| `readie.worker.memory.reserved` | Reserved memory in bytes, by `flavor`. Excludes idle warm containers and does not measure RSS. |
| `readie.worker.executors.active` | Acquired executors, by `flavor`. Excludes idle warm containers. |

Invalid reasons are `invalid_config`, `invalid_package`, `session_expired` and `session_busy`. Error reasons are `no_capacity`, `no_workers`, `timeout`, `worker_unavailable`, `provisioning_failed` and `internal`.

Query `readie_requests_total` to see counters for each router, outcome and reason. Verify that the `instance` label differs between live replicas. Query `readie_sandbox_ready_duration_seconds` to see worker readiness histograms. Both duration instruments use native histograms, so queries do not use `_bucket` or `by (le)`. For example, query the p95 in seconds for successful router requests:

```promql
histogram_quantile(0.95, sum(increase(readie_request_duration_seconds{outcome="success"}[24h])))
```

Set `OTEL_METRICS_EXPORTER=none` to disable metrics without disabling traces. See [Configure telemetry](/docs/contributing/configure-services#configure-telemetry) for per-service overrides.

## Stop the stack

Run the same target that stops the stack without export:

```bash
make shutdown
```

The target runs `docker compose down --remove-orphans` with the base Compose file. The collector is not in that file, so Compose removes it as an orphan. The command needs no Grafana variables.
