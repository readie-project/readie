---
title: View traces in Grafana
sidebar_position: 13
description: Enable optional trace export for the Compose stack and find a Readie execution trace in Grafana.
---

A trace shows how the router and worker handle a Readie call. The Compose stack runs without trace export by default. Use the observability override, `docker-compose.observability.yml`, to add a private collector and export execution traces to Grafana.

## Prerequisites

- The prerequisites from [Run the stack locally](/docs/contributing/run-the-stack#prerequisites), including an amd64 Linux gVisor host and a matching CPU generation and worker base image.
- `uv` for the Python 3.12 client example.
- Access to a Grafana stack with an OTLP endpoint and a traces data source to enable export and find traces.

## Enable export

1. Set the Grafana OTLP endpoint and Authorization header in the repository root `.env`. Replace the example values with the connection details for your Grafana stack. Keep the file out of version control.

   ```bash
   GRAFANA_OTLP_ENDPOINT="https://otlp.example.com/otlp"
   GRAFANA_OTLP_AUTH="Basic REPLACE_WITH_BASE64_CREDENTIALS"
   ```

   The Authorization value is `Basic` followed by the base64 encoding of `<instance_id>:<token>`, where the instance ID and the `glc_` access-policy token come from Grafana's OpenTelemetry connection details. Build the encoded value with:

   ```bash
   printf '%s' '<instance_id>:<token>' | base64 -w0
   ```

   Only `telemetry-agent` receives these values. It reads `otel-collector-config.yaml`, accepts OTLP/gRPC from the router and workers on the private Compose network, and sends traces to Grafana and the debug exporter. Compose publishes no collector port.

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

## Stop the stack

Run the same target that stops the stack without export:

```bash
make shutdown
```

The target runs `docker compose down --remove-orphans` with the base Compose file. The collector is not in that file, so Compose removes it as an orphan. The command needs no Grafana variables.
