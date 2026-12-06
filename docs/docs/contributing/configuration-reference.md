---
title: Configuration reference
sidebar_position: 10
description: Environment variables for the router, worker, executor, and pipeline, with defaults and effects.
---

This page lists every setting that the router, worker, executor, and pipeline read from their environment, with the default for each. For guidance on which settings to change first, see [Configure the services](/docs/contributing/configure-services).

## Conventions

- The default is the value used when the variable is unset.
- Durations in the router are plain numbers of seconds (`30`, `2.5`). Durations in the worker are Go duration strings (`500ms`, `30s`, `5m`, `1h`).
- Sizes in the worker accept a byte count or a suffix: `512Mi`, `4Gi`, `4GB`. The suffixes `Ki`, `Mi`, `Gi`, and `Ti` are powers of 1024. The suffixes `K`, `M`, `G`, `T`, `KB`, `MB`, `GB`, and `TB` are powers of 1000.
- Booleans in the worker accept `true`/`false`, `1`/`0`, and `t`/`f`.
- An invalid application setting stops the component at startup with an error that names the variable. SDK-managed OpenTelemetry settings can instead warn and fall back to SDK defaults.

## OpenTelemetry

The router and CPU/GPU workers configure tracing from standard, case-sensitive `OTEL_*` process environment variables. Export these variables before starting the service. The router does not load `OTEL_*` settings from its `.env` file. The worker loads its local `.env` outside production before initializing telemetry.

Compose reads the root `.env` for substitution and passes only explicitly declared variables. The base, local, and production configurations default to `OTEL_TRACES_EXPORTER=none` and set no collector endpoint. The optional observability override defaults to `otlp` and supplies `OTEL_EXPORTER_OTLP_ENDPOINT`. The table lists process defaults outside Compose.

| Variable                                                                 | Default                                       | Description                                                                                                                                                                                |
| ------------------------------------------------------------------------ | --------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `OTEL_SERVICE_NAME`                                                      | Router: SDK fallback; worker: `readie-worker` | Telemetry identity, independent of the network hostname `SERVICE_NAME`. Overrides `service.name` in resource attributes. Compose sets `readie-router` and `readie-worker`.                 |
| `OTEL_RESOURCE_ATTRIBUTES`                                               | empty                                         | Comma-separated resource attributes, such as `deployment.environment.name=production`. Can set `service.name` when `OTEL_SERVICE_NAME` is absent.                                          |
| `OTEL_SDK_DISABLED`                                                      | `false`                                       | `true` disables recording and exporter creation, including children of sampled parents.                                                                                                    |
| `OTEL_TRACES_EXPORTER`                                                   | `otlp`                                        | `otlp` or `none`; `none` disables recording and export. An empty value uses `otlp`. Other values fail startup unless `OTEL_SDK_DISABLED=true`.                                             |
| `OTEL_EXPORTER_OTLP_PROTOCOL`                                            | `grpc`                                        | Only OTLP/gRPC is supported. Other protocols fail startup when tracing is enabled.                                                                                                         |
| `OTEL_EXPORTER_OTLP_ENDPOINT`                                            | `https://localhost:4317`                      | Optional router and worker process setting for the collector URL. The observability override sets it to `http://telemetry-agent:4317`. `http` selects plaintext; `https` selects TLS.          |
| `OTEL_EXPORTER_OTLP_TIMEOUT`                                             | `10000`                                       | Export request timeout in milliseconds in both services. The router adapts this to the Python exporter's seconds API.                                                                      |
| `OTEL_EXPORTER_OTLP_HEADERS`                                             | empty                                         | Comma-separated exporter headers. Grafana credentials belong only on the collector.                                                                                                        |
| `OTEL_EXPORTER_OTLP_INSECURE`                                            | SDK transport default                         | SDK override for insecure transport; prefer an explicit URL scheme.                                                                                                                        |
| `OTEL_EXPORTER_OTLP_CERTIFICATE`                                         | system trust                                  | Path to a PEM CA certificate for collector TLS. Mount the file into the service container.                                                                                                 |
| `OTEL_EXPORTER_OTLP_CLIENT_CERTIFICATE`, `OTEL_EXPORTER_OTLP_CLIENT_KEY` | unset                                         | PEM client certificate and private key for collector mutual TLS.                                                                                                                           |
| `OTEL_TRACES_SAMPLER`                                                    | `parentbased_always_on`                       | Common SDK samplers: `always_on`, `always_off`, `traceidratio`, `parentbased_always_on`, `parentbased_always_off`, `parentbased_traceidratio`. Compose selects `parentbased_traceidratio`. |
| `OTEL_TRACES_SAMPLER_ARG`                                                | `1.0` for ratio samplers                      | Sampling probability from `0` to `1`. Compose reads `READIE_TRACE_SAMPLE_RATIO`, default `1.0`, into this value for router and workers.                                                    |
| `OTEL_BSP_SCHEDULE_DELAY`                                                | `5000`                                        | Batch processor export interval in milliseconds.                                                                                                                                           |
| `OTEL_BSP_MAX_QUEUE_SIZE`                                                | `2048`                                        | Maximum queued spans per service.                                                                                                                                                          |
| `OTEL_BSP_MAX_EXPORT_BATCH_SIZE`                                         | `512`                                         | Maximum spans per export batch.                                                                                                                                                            |

Each `OTEL_EXPORTER_OTLP_*` setting above also accepts a signal-specific `OTEL_EXPORTER_OTLP_TRACES_*` override, which takes precedence. On the router, use lowercase exporter and protocol values. Unset an endpoint, protocol, or timeout variable to fall back to its generic value or default. An empty value for one of these settings is invalid. The router reports errors for these settings under their trace-specific names, including when the value came from the generic variable. Disabled tracing skips loading the exporter options. SDK-native resource, sampler, and batch configuration retains the SDK's validation behavior.

The router starts a new trace for public requests and chooses its sampling decision. Workers honor the propagated parent decision under parent-based sampling. Client completion-report opt-in does not control server sampling. Both services allow five seconds for best-effort tracer shutdown after draining application work; delivery is not durable.

The executor, client library, pipeline, and playground do not initialize an exporting tracing SDK. Do not forward the services' telemetry environment or collector credentials into executor sandboxes.

### Collector deployment variables

Only the `telemetry-agent` service receives these variables. The base, local, and production configurations do not use them unless you select the observability override.

| Variable | Required when | Description |
| --- | --- | --- |
| `GRAFANA_OTLP_ENDPOINT` | Observability override selected | Collector upstream URL for the external OTLP/HTTP backend. Replaces the previous use of `OTEL_EXPORTER_OTLP_ENDPOINT` for the backend URL. |
| `GRAFANA_OTLP_AUTH` | Observability override selected | Collector Authorization header for Grafana. Never pass it to the router, workers, or sandboxes. |

The collector batches traces and exports to Grafana and the debug exporter. It has no published host port. Configure backend routing, authentication, and any filtering in `otel-collector-config.yaml`. See [View traces in Grafana](/docs/contributing/view-traces).

## Router

The router reads its settings from environment variables, or from a `.env` file in its working directory. Names are not case-sensitive. Unknown variables are ignored. The router validates settings once at startup and does not change them while it runs.

### Transport

| Variable              | Default             | Description                                                                                                                   |
| --------------------- | ------------------- | ----------------------------------------------------------------------------------------------------------------------------- |
| `SERVICE_NAME`        | `router`            | Name the router advertises to peers (`<name>:<port>`). The image sets `router`.                                               |
| `PORT`                | `50051`             | gRPC port. `0` lets the OS choose a free port.                                                                                |
| `BIND_HOST`           | `0.0.0.0`           | Address the server binds.                                                                                                     |
| `MAX_CONCURRENT_RPCS` | unlimited           | Cap on simultaneous gRPC calls.                                                                                               |
| `MAX_MESSAGE_BYTES`   | `16777216` (16 MiB) | Largest gRPC message in either direction.                                                                                     |
| `AUTH_TOKEN`          | empty (off)         | When set, client calls must carry `authorization: Bearer <token>`. See [Deploy with TLS](/docs/contributing/deploy-with-tls). |

### Placement

| Variable               | Default              | Description                                                                                                                                                                                                                                     |
| ---------------------- | -------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `MEMORY_HEADROOM`      | `0.9`                | Fraction (above 0, up to 1) of a worker's memory the router will commit.                                                                                                                                                                        |
| `DEFAULT_MEMORY`       | `1073741824` (1 GiB) | Memory, in bytes, given to a call whose `@remote` sets none. Accepts plain bytes only.                                                                                                                                                          |
| `CATALOGUE_DIR`        | empty                | Folder of `<flavor>.json` checkpoint catalogues. Empty means no checkpoint selection, so every call cold-starts. The compose file sets it to `/var/lib/readie/catalogues`. See [flavors and catalogues](/docs/concepts/flavors-and-catalogues). |
| `SESSION_WAIT_TIMEOUT` | `60`                 | Seconds a call waits for its turn when its session is already busy.                                                                                                                                                                             |
| `EXECUTION_TIMEOUT`    | `3600`               | Seconds an execution may run before it times out.                                                                                                                                                                                               |

### Liveness and clean-up

| Variable                  | Default | Description                                                          |
| ------------------------- | ------- | -------------------------------------------------------------------- |
| `PROBE_INTERVAL`          | `5`     | Seconds between health probes of each worker.                        |
| `PROBE_TIMEOUT`           | `2`     | Seconds one probe may take.                                          |
| `PROBE_FAILURE_THRESHOLD` | `3`     | Failed probes in a row before a worker is removed.                   |
| `REAPER_INTERVAL`         | `5`     | Seconds between clean-up sweeps.                                     |
| `WORKER_TTL`              | `30`    | Seconds without contact before a worker is dropped.                  |
| `EXECUTOR_TTL`            | `600`   | Seconds an idle sandbox record is kept before the router forgets it. |
| `EXECUTOR_ERROR_TTL`      | `60`    | Seconds a sandbox record in an error state is kept.                  |
| `SHUTDOWN_GRACE`          | `25`    | Seconds to finish in-flight calls on shutdown.                       |

### Logging

| Variable     | Default | Description                            |
| ------------ | ------- | -------------------------------------- |
| `LOG_LEVEL`  | `info`  | `debug`, `info`, `warning` or `error`. |
| `LOG_FORMAT` | `json`  | `json` or `console`.                   |

### Tracing and client reports

Tracing uses the shared [OpenTelemetry settings](#opentelemetry). The former `OTEL_AGENT_ENDPOINT` setting is removed; use `OTEL_EXPORTER_OTLP_ENDPOINT`.

| Variable                     | Default | Description                                                                                                |
| ---------------------------- | ------- | ---------------------------------------------------------------------------------------------------------- |
| `CLIENT_REPORT_TTL`          | `300`   | Positive, finite seconds of report grace after execution teardown, capped by the original active deadline. |
| `CLIENT_REPORT_CAPACITY`     | `10000` | Maximum active grants plus accepted-report tombstones. `0` disables issuance.                              |
| `CLIENT_REPORT_MAX_DURATION` | `86400` | Positive, finite maximum reported monotonic duration in seconds.                                           |
| `CLIENT_REPORT_START_WINDOW` | `60`    | Non-negative, finite seconds a reported start may precede the router reading the request header.          |
| `CLIENT_REPORT_CLOCK_SKEW`   | `5`     | Non-negative, finite seconds of client wall-clock difference accepted on reported start and end times.    |

An active grant initially lasts `SESSION_WAIT_TIMEOUT + EXECUTION_TIMEOUT + CLIENT_REPORT_TTL`. Teardown can shorten but never extend it. Expiry uses monotonic time. Reports and grants are process-local and disappear on restart. See [Configure client reports](/docs/contributing/configure-services#configure-client-reports).

The router image also sets `APP_ENV=production`. The router does not read it.

## Worker

The worker reads environment variables only, plus a `.env` file in its working directory when `APP_ENV` is not `production`. The image sets `APP_ENV=production`, so the file is skipped in containers.

### Identity and connections

| Variable        | Default                          | Description                                                                      |
| --------------- | -------------------------------- | -------------------------------------------------------------------------------- |
| `PORT`          | required (image: `50052`)        | gRPC port.                                                                       |
| `SERVICE_NAME`  | required (image: `worker`)       | Hostname the router uses to reach this worker, combined with `PORT`.             |
| `ROUTER_URI`    | required (image: `router:50051`) | The router's address, for registration.                                          |
| `WORKER_DIR`    | required (image: `/shared`)      | Absolute path for per-sandbox folders and bundles. A volume.                     |
| `WORKER_ID`     | `worker-1`                       | Unique ID the worker registers under. Must be unique for each worker in a fleet. |
| `WORKER_FLAVOR` | `cpu` (image build arg)          | `cpu` or `gpu`. Sent to the router, which sends GPU calls only to `gpu` workers. |

The checkpoint and root filesystem location is fixed at `/var/lib/readie` inside the image. It cannot be changed with a setting.

### Capacity

| Variable                      | Default         | Description                                                                               |
| ----------------------------- | --------------- | ----------------------------------------------------------------------------------------- |
| `WORKER_MEM_TOTAL`            | `4Gi`           | Memory the worker offers to the router. Must match the memory the container actually has. |
| `WORKER_GPU_TOTAL`            | `0`             | GPU memory the worker offers. Set it on `gpu` workers.                                    |
| `WORKER_MAX_EXECUTORS`        | `0` (unlimited) | Most sandboxes at once.                                                                   |
| `WORKER_UTILIZATION_INTERVAL` | `10s`           | How often the worker reports load to the router.                                          |

### Memory growth

| Variable                | Default | Description                                                                            |
| ----------------------- | ------- | -------------------------------------------------------------------------------------- |
| `DEFAULT_CONTAINER_MEM` | `1Gi`   | Memory limit for a call that carries no budget.                                        |
| `MEM_GROWTH_THRESHOLD`  | `0.9`   | Fraction of the limit in use that triggers an increase. Must be above 0 and at most 1. |
| `MEM_GROWTH_FACTOR`     | `2.0`   | The limit is multiplied by this when it grows. Must be above 1.                        |

Growth stops at the call's `max_memory`, or at the worker's capacity when the call sets none.

### Sandbox runtime

| Variable                 | Default                                     | Description                                                                                                     |
| ------------------------ | ------------------------------------------- | --------------------------------------------------------------------------------------------------------------- |
| `RUNSC_BINARY`           | `/usr/local/bin/runsc`                      | Path to the gVisor binary. Absolute.                                                                            |
| `RUNSC_ROOT`             | `/run/readie-runsc`                         | gVisor's state directory, owned by this worker. Absolute.                                                       |
| `SANDBOX_NETWORK`        | `sandbox`                                   | `none`, `sandbox` or `host`, passed to gVisor as `--network`.                                                   |
| `SANDBOX_HOST_UDS`       | `create`                                    | Whether a socket made inside the sandbox is visible on the host. The executor needs it.                         |
| `SANDBOX_OVERLAY`        | `root:memory`                               | Copy-on-write layer over the shared root filesystem. Values starting `all:` or containing `:self` are rejected. |
| `SANDBOX_PLATFORM`       | empty                                       | gVisor platform. Empty uses gVisor's default.                                                                   |
| `SANDBOX_IGNORE_CGROUPS` | `false`                                     | Skip cgroup enforcement. Compose sets `true` through `READIE_IGNORE_CGROUPS`.                                   |
| `SANDBOX_GPU`            | `true` on a `gpu` worker, otherwise `false` | Enables gVisor's NVIDIA proxy in the sandbox.                                                                   |
| `SANDBOX_DEBUG`          | `false`                                     | Turns on gVisor debug logging.                                                                                  |
| `SANDBOX_DEBUG_LOG_DIR`  | `/var/log/runsc`                            | Where that debug log goes.                                                                                      |
| `CGROUP_PARENT`          | `/readie`                                   | Parent cgroup for sandboxes.                                                                                    |
| `SANDBOX_IDLE_TTL`       | `5m`                                        | How long a finished session's sandbox stays warm before it is destroyed. `0` or negative turns reaping off.     |

`SANDBOX_NETWORK`, `SANDBOX_HOST_UDS`, `SANDBOX_OVERLAY` and `SANDBOX_GPU` are part of a checkpoint's compatibility check. They must match the values the checkpoints were captured with. See [Checkpoints](/docs/concepts/checkpoints).

Each sandbox is also limited to half a CPU (quota 50000 per period 100000) and 100 processes. These two limits are fixed in the code.

### Checkpoints

| Variable | Default | Description |
| --- | --- | --- |
| `CHECKPOINT_STRICT_COMPAT` | `true` | If the mounted checkpoints do not match this worker, `true` drops them (cold starts only, logged as an error). `false` keeps them and logs a warning, so restores that fail fall back to cold starts. |
| `CHECKPOINT_TIMEOUT` | `5m` | Longest a checkpoint operation may take. |

### Timeouts

| Variable                 | Default | Description                                                    |
| ------------------------ | ------- | -------------------------------------------------------------- |
| `EXECUTION_TIMEOUT`      | `1h`    | Longest one execution may run.                                 |
| `DIAL_TOTAL_TIMEOUT`     | `60s`   | Total time to connect to a sandbox's executor.                 |
| `RESPONSE_IDLE_TIMEOUT`  | `30s`   | Longest silence from the executor while a result is streaming. |
| `RUNSC_COMMAND_TIMEOUT`  | `30s`   | Time limit for one gVisor command.                             |
| `CONTAINER_STOP_TIMEOUT` | `2s`    | Time a sandbox gets to stop.                                   |
| `CLEANUP_TIMEOUT`        | `30s`   | Time allowed for clean-up work.                                |
| `SHUTDOWN_TIMEOUT`       | `30s`   | Time allowed for shutdown.                                     |

### Streaming and logging

| Variable         | Default | Description                                                                                                       |
| ---------------- | ------- | ----------------------------------------------------------------------------------------------------------------- |
| `STREAM_LOGS`    | `true`  | Read by the worker but has no effect: function output reaches the client inside the result, not as a live stream. |
| `STREAM_STATS`   | `true`  | Stream resource statistics.                                                                                       |
| `STATS_INTERVAL` | `1s`    | Statistics interval.                                                                                              |
| `LOG_LEVEL`      | `info`  | A Go `slog` level: `debug`, `info`, `warn`, `error`. The local compose file sets `debug`.                         |
| `LOG_FORMAT`     | `json`  | `json` or `text`.                                                                                                 |

## Executor

The executor runs inside the sandbox. Its environment is set by the sandbox spec that the worker and the pipeline write, so they rarely need to be set manually.

| Variable               | Default           | Description                                                                                                                      |
| ---------------------- | ----------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| `EXECUTOR_DIR`         | required          | Folder where the executor makes its socket. The spec sets it. The executor refuses to start without it.                          |
| `EXECUTOR_SOCKET_NAME` | `executor.sock`   | Socket file name.                                                                                                                |
| `EXECUTOR_CHUNK_SIZE`  | `1048576` (1 MiB) | Bytes per read and write on the socket. Positive integer.                                                                        |
| `READIE_PREIMPORT`     | empty             | Comma-separated modules imported before the checkpoint is taken. This is how a checkpoint ends up with libraries already loaded. |
| `EXECUTOR_MODE`        | `sandbox`         | `capture`, `measure` or `sandbox`. Any other value falls back to `sandbox`.                                                      |

## Pipeline

The pipeline builds checkpoints offline. Settings come from environment variables, and command-line flags override them. The root `make` targets pass some of these values with different defaults from the table below. See [Make targets](/docs/contributing/make-targets).

| Variable | Default | Description |
| --- | --- | --- |
| `FLAVOR` (or `READIE_FLAVOR`) | `cpu` | `cpu` or `gpu`. Which generation to build. |
| `READIE_PLANNER` | `greedy` | Planner: `greedy` (adds the checkpoint that lowers total cost most, round by round), `kmedoids`, `knapsack`, `jaccard` or `fixed`. See [Building checkpoints](/docs/architecture/building-checkpoints). |
| `READIE_MAX_CHECKPOINTS` | `8` | Most checkpoints a plan may produce. |
| `READIE_SIZE_BUDGET_MB` | `2048.0` | Total checkpoint size budget in MB. |
| `READIE_ALPHA` | built-in default | Size-versus-time weight in seconds per MB, rounded to 6 decimals. Must be positive. See [cost model](/docs/concepts/cost-model). |
| `READIE_CHECKPOINT_TIMEOUT` | `300.0` | Seconds a sandbox may take to checkpoint. |
| `READIE_PROFILE_SAMPLES` | `3` | `analyze` only. Timings per package, each after emptying the host's file cache. The median is kept. Must be at least 1. |
| `READIE_DROP_CACHES_FILE` | `/proc/sys/vm/drop_caches` | `analyze` only. The file written to empty the cache. Writing it needs root and empties the cache of the whole host. `make analyze` sets it to a mount of the host's file. |
| `READIE_DATA_DIR` | the pipeline's `data/` folder | Corpus and package metadata. |
| `READIE_BASE_IMAGE` | empty | `analyze` only. The image being measured, written to the metadata as `base_image`. `make analyze` sets it from `ROOTFS_BASE_IMAGE`. |
| `READIE_PLAN_DIR` | empty (use the output folder) | Where the plan, spec fingerprint and `rootfs-requirements.txt` go. |
| `BASE_DIR` | `/app/executorfs` | The sandbox bundle (config plus root filesystem). |
| `EXECUTOR_DIR` | `/app/executor` | Host-side output folder for checkpoints and the manifest. |
| `ROOTFS_PYTHONPATH` | `/usr/local/lib/python3.12/dist-packages` | Python path inside the root filesystem. Set it with the build argument of the same name when the base image keeps packages in `site-packages`. |
| `SANDBOX_NETWORK` | `sandbox` | Must match the worker. |
| `SANDBOX_HOST_UDS` | `create` | Must match the worker. |
| `SANDBOX_OVERLAY` | `root:memory` | Must match the worker. Same restrictions as above. |
| `OCISPEC_BINARY` | `/usr/local/bin/ocispec` | Path to the spec generator. |
| `RUNSC_BINARY` | `runsc` | gVisor binary used for capture. |

Corpus generation requires a hosted model and, for real code, Kaggle and Hugging Face access. This authoring step is not needed to build checkpoints, and it builds the corpus for the flavor in `FLAVOR` only.

| Variable | Default | Description |
| --- | --- | --- |
| `AZURE_ENDPOINT` | required | Model endpoint. |
| `AZURE_API_KEY` | required | API key. Keep it out of version control. |
| `AZURE_MODEL_NAME` | required | Model or deployment name. |
| `KAGGLE_API_TOKEN` | required when a Kaggle source has weight | Kaggle access token. |
| `HF_TOKEN` | required when a Hugging Face source has weight | Hugging Face access token. |
| `READIE_CORPUS_TOTAL` | `2000` | New items one run appends to the corpus for the flavor. The corpus is only added to. |
| `READIE_CORPUS_SOURCE_WEIGHTS` | empty | Comma-separated `source=weight` pairs that override the default mix. A weight of `0` disables a source. Sources are `kaggle`, `kaggle_notebook`, `huggingface`, `huggingface_notebook`, `agent_short`, `agent_notebook` and `agent_fix`. |
| `READIE_CORPUS_BATCH` | `10` | Candidates requested from a source per call. |
| `READIE_CORPUS_SEED` | unset | Integer that makes the schedule repeatable. |
| `READIE_CORPUS_REWRITE` | `1` | Set to `0` to skip the model rewrite that replaces reads of missing files with generated stand-in data. Mechanical fixes of notebook syntax always apply. |
| `READIE_CORPUS_REWRITE_MAX_CHARS` | `60000` | Items with more code than this are left as they are instead of being rewritten. |
| `READIE_CORPUS_REWRITE_WORKERS` | `6` | Rewrite model calls that run at the same time. |

## Shared planner constant

The planner constant `READIE_ALPHA` is shared between the pipeline and the router. The router reads the value from the catalogue that the pipeline writes, so it is not set on the router.

## See also

- [Configure the services](/docs/contributing/configure-services)
- [Make targets](/docs/contributing/make-targets)
- [Build checkpoints](/docs/contributing/build-checkpoints)
