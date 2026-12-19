# Security

Readie is a research platform for running untrusted Python on shared
infrastructure. Two of its trust boundaries are inherent to that purpose and are
not defects. They are documented here so that they are not mistaken for
oversights, and so that the boundaries that are defects are not mistaken for
design. The documentation site describes the same model in
[Security model](https://readie.org/docs/architecture/security-model) and
[Security](https://readie.org/docs/architecture/security).

## Reporting a vulnerability

Report a vulnerability privately through a GitHub security advisory on this
repository: select **Security**, then **Report a vulnerability**. Do not open a
public issue for anything exploitable.

Include what you did, what happened, and which component is affected. A proof of
concept helps, but a working exploit is not required.

## The trust model

```text
user's process            router            worker              sandbox
┌──────────────┐        ┌────────┐        ┌────────┐        ┌────────────┐
│readie-client │──gRPC─▶│ router │──gRPC─▶│ worker │──uds──▶│  executor  │
│              │◀───────│        │◀───────│        │◀───────│ user code  │
└──────────────┘        └────────┘        └────────┘        └────────────┘
       ▲                                                           │
       └─────────────────────── boundary 1 ────────────────────────┘
                                                └── boundary 2 ────┘
```

### Boundary 1: the client unpickles what the cluster sends

`readie.CloudpickleCodec.decode_result` calls `cloudpickle.loads` on bytes that
arrived over the wire. Unpickling executes arbitrary code by design. A
compromised router or worker can therefore run code in the user's own process,
with that user's filesystem and credentials.

Validating the payload cannot prevent this, because returning live Python objects
is the feature. The risk is confined to one place. `ResultCodec`
(`pkg/src/readie/codec.py`) is a `Protocol`, so a deployment that cannot accept
this boundary can supply a codec restricted to a safe format. The cost is that the
client can no longer return arbitrary objects.

Point a client only at a router that you trust as much as the machine the client
runs on.

### Boundary 2: the sandbox runs arbitrary user code

Running arbitrary user code is the product. Containment is gVisor: the executor
runs under `runsc`, which handles syscalls in userspace and does not pass them to
the host kernel. The worker adds the following controls:

- Network access is on by default, for `@remote(packages=...)`. The worker passes
  `SANDBOX_NETWORK` straight through to `runsc --network` and defaults to
  `sandbox` when the variable is unset. A deployment therefore gets real, routed
  network access by default, because installing packages at request time (`uv pip
install` reaching PyPI) is the common case this project is built around. Set
  `SANDBOX_NETWORK=none` explicitly for the strict, network-isolated posture;
  `none` is a deliberate opt-out and not the default. In every mode, packages
  installed at request time carry the supply-chain risk of an unpinned or
  mistyped package name. When network access is needed, prefer `sandbox` over
  `host`: `host` shares the worker's own network namespace with sandboxed code,
  whereas `sandbox` keeps gVisor's own netstack isolation. Setting
  `SANDBOX_NETWORK=sandbox` is what makes the worker provision a real network
  namespace for the sandbox to join (see "Sandbox networking" in
  [`worker/README.md`](worker/README.md)). There is no separate opt-in, so
  choosing `sandbox` means real, routed network access and not a loopback-only
  network. Provisioning excludes the worker's own Docker-network subnet and
  link-local addresses (`169.254.0.0/16`, where cloud metadata endpoints live)
  from a sandbox's egress. The network access exists to reach PyPI, and it is not
  a path back to the router (unauthenticated by default, see below) or to sibling
  containers.
- Package requirements are validated by the router, not trusted from the client.
  The router parses every `packages` entry as a PEP 508 requirement and rejects
  anything else, which includes anything that could be read as a `uv` option
  (such as `--index-url=...`). The worker then passes the entries to `uv` as
  positional arguments after `--`, never through shell text.
- A read-only shared rootfs with a per-sandbox copy-on-write overlay, so that one
  execution cannot alter what the next one starts from. The worker rejects an
  `all:` overlay, because it would hide the executor's socket, and any `:self`
  overlay, because it would write into the tree that every sandbox shares.
- CPU, memory, and PID limits per container. The memory limit comes from the
  request's resource budget. The CPU limit (half a core) and the PID limit (100)
  are fixed values in the worker.
- One socket, one interpreter, and one execution at a time, so that the code of
  two users is never co-resident in one address space.

The residual risk is a gVisor escape. `runsc` is pinned by release in one place,
the `runsc` stage of `pipeline/Dockerfile`. The capture tool copies it from there,
and the worker inherits it through `readie-worker-base`. Floating that pin would
also silently invalidate every checkpoint, because the save format is not stable
across releases. Track
[gVisor's advisories](https://github.com/google/gvisor/security/advisories) and
update the pin together with regenerating the checkpoints. A worker rebuilt on a
new base picks up a patched `runsc`, whereas `make worker-image` alone does not.

## Deployment expectations

By default, the router and worker speak plaintext gRPC with no authentication.
Security is opt-in so that local runs, tests, and the compose healthchecks work
without certificates. Configure both controls before exposing the router:

- Authorization (bearer token). Set the router's `AUTH_TOKEN` and give the same
  token to clients as `READIE_AUTH_TOKEN`. The router then requires the token on
  `ProxyService`, the only path that runs code, so reaching the port is no longer
  enough to execute code on the cluster. The check is a server interceptor over a
  pluggable `Authenticator` (`grpcserver/auth.py`), so a deployment can replace the
  shared token with JWT or per-tenant validation. Health checks, reflection, and
  `RegistryService` (workers) are exempt.
- Transport (TLS). NGINX terminates TLS. See [`nginx/README.md`](nginx/README.md).

The router-to-worker call (`ExecutionService`) and the worker's own server are not
secured, by design (the "external only" boundary). They remain plaintext with no
authentication. Run the router-to-worker mesh on a private network, and do not
expose the worker's port. Do not expose the router's port to anyone you would not
give a shell to.

### Telemetry export

The base Compose stack disables trace and metric export by default and requires no
Grafana credentials. The [observability overlay](docs/docs/contributing/view-traces.md)
configures only the router and CPU/GPU workers to send traces and metrics by plaintext
OTLP/gRPC to `telemetry-agent:4317` on the private container network.
The collector has no published host port. It owns batching, backend routing, and
Grafana authentication through collector-only `GRAFANA_OTLP_ENDPOINT` and
`GRAFANA_OTLP_AUTH`. Do not forward these credentials or the service telemetry
environment into executor sandboxes. Grant the collector `metrics:write` and
`traces:write` when both signals are enabled.

The playground's `/stats` route reads metrics from Grafana with separate
credentials, `PLAYGROUND_STATS_*`. Give it a token with the `metrics:read` scope
only. The direct instruments use bounded labels for outcome, failure reason, flavor
and startup type, with no request or session identifiers. Resource identity separates
live instances. Do not give the playground a token that can read traces, which can
contain request and session identifiers, or write telemetry.

For a collector outside this trusted network, configure its TLS listener and
use an `https://` exporter endpoint with CA and optional client certificates.
Exporter TLS is separate from inbound service RPC security. See
[Configure telemetry](https://readie.org/docs/contributing/configure-services#configure-telemetry).
Metrics do not depend on trace sampling or client completion reports. The
router reads failure reasons only from internal worker RPC trailers and accepts
only fixed values. Client-supplied metadata cannot set those reasons.

### Executor telemetry

The executor has no collector connection or OpenTelemetry dependency. After its
result, it writes a bounded JSON trailer over the existing Unix socket. The
worker waits for its local gRPC end notification before collecting it and reconstructs sampled spans with
`readie.telemetry.source=executor_report` under a worker-selected trace context.
The worker never unpickles the result or accepts executor-selected trace IDs.

The [telemetry trailer contract](docs/docs/architecture/executor-protocol.md#telemetry-trailer)
bounds size, phases, socket time and concurrent readers. Validation checks required
fields, integer bounds, intervals, clock placement, and allowlisted categories.
No arguments, results, output, package specifications, or exception text enter
spans or telemetry diagnostics. Missing, invalid, or dropped telemetry does not
change the completed execution result or trigger a retry.

User code shares the executor process, so timings remain untrusted assertions.
Do not use them for billing or authoritative availability data. Crashes and
incomplete results can lose all executor observations.

### Client telemetry

The collector remains private. Opted-in clients submit bounded completion reports
to `ProxyService/SubmitClientReport` on the router. The RPC follows the same
bearer authentication policy as execution and additionally requires an opaque,
256-bit per-execution capability delivered in initial metadata. Capabilities
bind reports to server-held trace context, not client-chosen request or span IDs.
The router ignores incoming public trace context, sampling flags, and baggage;
router-to-worker propagation remains enabled.

Capabilities and idempotency records are bounded and process-local. Expiry,
restarts, rate limits, and queue overflow can lose reports. Identical retries do
not emit additional spans; conflicting submissions are rejected. NGINX applies
separate body and per-IP rate limits, and the router validates a decoded report
of at most 1 KiB. These controls do not provide tenant quotas or durable delivery.
Never log report bodies or capabilities.

The router checks the start against grant issuance and both the reported and
monotonic-derived ends against receipt. See the [validation window](router/README.md#client-completion-reports).
Reports include timestamps, monotonic duration, outcome, and allowlisted error
categories, not exception messages, types, tracebacks, arguments, or results.
Synthetic child spans carry `readie.telemetry.source=client_report`. A capability
proves authorization to report for an execution, not the truth of a report.
Do not use these observations for billing or authoritative availability data.

### The playground service

The docs playground (`playground/`) accepts visitor code over HTTPS, builds a
wrapper in a generated module, and calls Readie through the client, as any user
would. The wrapper stores visitor source as a string and executes it on Readie,
in the worker's sandbox. The service still handles
visitor-derived input, so it is contained:

- It runs under gVisor (`runtime: runsc`) as a non-root user, with all capabilities
  dropped, no-new-privileges, a read-only root filesystem, a small `noexec` tmpfs, and
  pid and memory limits.
- nginx is the only published container. It forwards `/playground/` to the service, and
  on `run.readie.org` forwards the root path to its `/run` route, `/mcp` to its MCP
  route and `/stats` to its usage statistics. That hostname serves nothing else, so it
  cannot reach the router. `/stats` runs no code and returns aggregate counts and
  latencies from a cache, with its own nginx rate limit. The
  service calls the Readie server that the client uses by default, over TLS, through that
  server's nginx like any other client. It sits on the normal compose network and has
  outbound network access, so a compromise could reach other hosts.
- It holds a Readie token that only the playground uses, so a compromise exposes a
  token with no other use. Run the playground against a dedicated Readie server with
  `SANDBOX_NETWORK=none` on its workers where possible.
- The public `/playground/run`, `/playground/mcp`, `run.readie.org` and `run.readie.org/mcp`
  routes are rate limited per client address, by nginx
  (`limit_req`, a looser backstop) and by the service (429 past the limit). It adds
  no fixed execution memory budget or application concurrency cap. NGINX retains
  its body-size cap and proxy timeout; the service retains code-size, output and
  container memory limits. Worker
  capacity accounting is separate from hard resource enforcement: Compose defaults
  `SANDBOX_IGNORE_CGROUPS` to `true` for development compatibility. Configure cgroup
  enforcement on hosts that require hard sandbox resource limits.
- HTTP execution is anonymous and uses the service's Readie credentials. Router
  authentication authenticates the service, not each HTTP caller. CORS restricts
  browser access and does not authenticate requests from cURL or other clients.
  Every request executes once and can select memory, timeouts,
  packages, GPUs, sessions and checkpoints. Resource exhaustion remains possible;
  use a dedicated backend for public traffic.
- Sessions have caller-supplied identifiers and no per-caller ownership check.
  Anyone who knows a session identifier can submit code to its interpreter. Do not
  use sessions to separate mutually untrusted callers or put secrets in shared
  sessions. The public SSE route cancels its backend tasks when the stream closes.
- `/run` and the MCP tool `run_python` at `/mcp` are the only execution routes. Both pass
  the same admission checks and share one rate limiter, so the MCP route accepts no
  request that `/run` refuses. The MCP route is anonymous, as `/run` is: any agent can
  connect to it, and the code that an agent sends runs with the service's Readie
  credentials. Listing tools and creating session identifiers run no code and are not
  rate limited by the service. The former `/eval/run`
  route is removed, along with its special proxy rule and larger code-size setting. The
  docs frontend performs comparisons with two independent `/run` requests.

## Non-vulnerabilities

- A remote function reading its own container's filesystem. The sandbox has a
  shared read-only base and a private overlay, and this is the intended surface.
- Resource exhaustion by a submitted function. The container limits and the
  execution deadline bound it, and both are configurable. Denial of service by an
  authenticated user is an operational concern and not a vulnerability.
- Reading `pipeline/data/**/*.json`. This is generated corpus data and contains no
  secrets.

## Secrets

`pipeline` reads `AZURE_API_KEY`, `AZURE_ENDPOINT`, `KAGGLE_API_TOKEN` and
`HF_TOKEN` for corpus generation. It reads them from the environment or from a
`.env` file, both of which are git-ignored, and never writes them to the corpus,
the manifests, or a log line. Corpus generation downloads code from Kaggle and
the Hugging Face Hub and parses it, but never executes it.
Corpus generation is an offline authoring step and is not part of the serving
path.
