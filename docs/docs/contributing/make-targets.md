---
title: Make targets
sidebar_position: 11
description: Root Makefile targets and variables, including which targets require an amd64 gVisor host.
---

The `Makefile` in the repository root is the single entry point for building images, running the checks for every component, and starting the stack. Run `make help` to print the annotated targets.

Run all commands from the repository root. Pass variables on the command line, for example `make generation FLAVOR=gpu`.

## Variables

| Variable | Default | Description |
| --- | --- | --- |
| `FLAVOR` | `cpu` | Which generation to build: `cpu` or `gpu`. Every artifact path and image name includes the flavor, so the two flavors do not overwrite each other. See [flavors and catalogues](/docs/concepts/flavors-and-catalogues). |
| `TAG` | UTC timestamp (`YYYYMMDD-HHMMSS`) | Tag added to the worker image, alongside `latest`. |
| `ANALYZE_EXCLUDE` | `google` | Space-separated packages `make analyze` skips, with everything under them. |
| `ANALYZE_DEFER` | empty | Space-separated packages `make analyze` measures after all others, with everything under them. The remaining packages are measured most-used first, by the number of corpus requests that use them. |
| `ANALYZE_ONLY_KNOWN` | empty | Set to `1` to make `make analyze` walk only the names in the finished metadata file, and not the installed packages or the corpus's imports. It requires that file, measured in the same image with the same package versions. |
| `ANALYZE_SAMPLES` | `3` | Timings per package in `make analyze`, each after emptying the host's file cache. The median is kept. |
| `ANALYZE_FRESH` | empty | Set to `1` to make `make analyze` ignore an unfinished run and the earlier metadata, and measure every package again. By default it continues an unfinished run in the same image. |
| `ROOTFS_REQUIREMENTS` | `pipeline/rootfs-requirements.txt` (empty) | File of distribution names, relative to the repository root, that the root filesystem installs on top of `ROOTFS_BASE_IMAGE`. `make rootfs-requirements` writes one from a plan. |
| `ROOTFS_REQUIREMENTS_STRICT` | `false` | When `true`, the image build fails if a listed distribution does not install. Otherwise the failures are listed in `/etc/readie-rootfs-skipped.txt` in the root filesystem. |
| `ROOTFS_PYTHONPATH` | `/usr/local/lib/python3.12/dist-packages` | Where the root filesystem's Python keeps packages. The `python:3.12` images use `/usr/local/lib/python3.12/site-packages`. |
| `ROOTFS_APT_PACKAGES` | empty | Debian or Ubuntu packages, comma separated, that the root filesystem installs before the distributions. Use it for the system libraries that wheels load and the base image lacks. |
| `ROOTFS_EXTRA_INDEX_URL` | empty | Extra package indexes for pins that the default one lacks, comma separated when there are several. With any set, the install looks at every index for the best match, so each listed index can supply any package name. Set it empty for a base whose pins are all on PyPI. |
| `PLAN_DIR` | `pipeline/plan/<flavor>` | Where `make rootfs-requirements` writes the plan and the list. |
| `REUSE_PLAN_DIR` | empty | A plan directory from an earlier `make rootfs-requirements`, relative to the repository root. When set, `make capture` mounts it into the container and reuses that plan instead of planning again. When empty, `capture` plans inside the container. |
| `CAPTURE_CPUSET` | empty | Cores the `make capture` container may use, as a value for Docker's `--cpuset-cpus`, for example `0-7`. A sandbox sees as many CPUs as its container has, and a restored sandbox keeps the count it was captured with, so the worker container needs the same number of cores. When empty, the container is not pinned. |
| `READIE_PLANNER` | `greedy` | Checkpoint planner: `greedy`, `kmedoids`, `knapsack`, `jaccard`, or `fixed`. |
| `READIE_MAX_CHECKPOINTS` | `15` | Most checkpoints a plan may produce. |
| `READIE_SIZE_BUDGET_MB` | `2048.0` | Total size budget for checkpoints, in MB. |
| `READIE_ALPHA` | set in the Makefile | Size-versus-time weight. See [cost model](/docs/concepts/cost-model). |

The four `READIE_*` planner values are set with `:=` in the Makefile. A value passed on the command line takes precedence, for example `make capture READIE_ALPHA=<seconds-per-mb>`. A value that is only exported in the shell does not.

These values can differ from the pipeline's own defaults (for example 8 checkpoints), because `make capture` always passes its own values to the pipeline. See [Configuration reference](/docs/contributing/configuration-reference#pipeline).

The following names are derived from `FLAVOR`:

| Name | Value |
| --- | --- |
| `ARTIFACTS_DIR` | `pipeline/out/<flavor>` |
| `CATALOGUE_DIR` | `catalogues` |
| `PIPELINE_IMAGE` | `readie-pipeline-<flavor>:latest` |
| `ANALYZER_IMAGE` | `readie-pipeline-analyzer-<flavor>:latest` |
| `WORKER_BASE` | `readie-worker-base-<flavor>:latest` |
| `WORKER_IMAGE` | `readie-worker-<flavor>` |
| `ROOTFS_BASE_IMAGE` | `gcr.io/kaggle-images/python` for `cpu`, `gcr.io/kaggle-gpu-images/python` for `gpu` |

## Everyday targets

| Target | What it does |
| --- | --- |
| `all` | Generate protos, then lint, type-check and test everything. |
| `install` | Sync every Python virtual environment from its lockfile and download Go modules. |
| `lint` | Lint every component, and lint and format-check the protos. |
| `type` | Type-check the Python components. The Go worker has no `type` target. |
| `test` | Test every component. The worker tests run with the race detector. Most tests use fakes and run anywhere. |
| `system-test` | Run the system suite in `e2e/`: build and start NGINX, the router and a gVisor worker, run the installed SDK against them over TLS, and remove the stack. Needs a Linux/amd64 host with Docker, Docker Compose v2, OpenSSL and Python 3.12. |
| `help` | List the annotated targets. |

The command `make lint type test` repeats the component checks in CI. CI also runs `make system-test` as the `system` job.

### Per-component targets

A pattern rule forwards `<component>-<verb>` to that component's own Makefile. The components are `router`, `pkg`, `executor`, `pipeline`, `playground` and `worker`.

```bash
make worker-test      # same as: make -C worker test
make router-lint
make pkg-type
make pipeline-test
make pipeline-corpus FLAVOR=gpu ARGS="--total 500"   # append 500 new items to the flavor's corpus
```

The worker's lint target pins `GOTOOLCHAIN=go1.26.0`, matching `worker/go.mod`.
Run `make worker-tools` to install the compatible `golangci-lint` release pinned
in `worker/Makefile`, including after a toolchain update.

`pipeline-corpus` forwards to the pipeline's own `corpus` target. It needs the `corpus` extra and the credentials listed in [Configuration reference](/docs/contributing/configuration-reference#pipeline). `make generation` does not build a corpus.

See [Repo map](/docs/contributing/repo-map) for the contents of each component.

## Proto targets

Generated code is committed. After editing a `.proto` file, run `make protos` and commit the result. See [Changing protos](/docs/contributing/changing-protos).

| Target | What it does |
| --- | --- |
| `protos` | Regenerate all gRPC stubs (Python and Go). |
| `protos-python` | Regenerate the router and client Python stubs with the generator from each component's lockfile. |
| `protos-go` | Regenerate the worker's Go stubs. |
| `protos-lint` | Lint and format-check the protos with `buf`. |
| `protos-fmt` | Format the protos in place. |
| `protos-breaking` | Check the protos for breaking changes against `main`. |
| `clean-protos` | Remove the generated Python stubs. |

## Checkpoint build targets

These targets build the images that hold checkpoints and require Docker. Targets with `yes` or `amd64 only` in the gVisor column work only on an amd64 Linux host with real gVisor, and do not work on Apple Silicon or in CI. For the procedure, see [Build checkpoints](/docs/contributing/build-checkpoints).

| Target | gVisor | What it does |
| --- | --- | --- |
| `rootfs-requirements` | no | Plan on the host with `plan --no-spec` and write the distributions the plan needs to `$(PLAN_DIR)/rootfs-requirements.txt`. Needs `uv`, and no Docker or gVisor. See [Build checkpoints](/docs/contributing/build-checkpoints#use-a-minimal-root-filesystem). |
| `pipeline-image` | no | Build the offline pipeline image. |
| `analyzer-image` | amd64 only | Build the analyzer image (the pipeline on the base image itself). |
| `analyze` | amd64 only | Measure every package the flavor's base image installs. Writes `pipeline/data/metadata/<flavor>.json`, including the version of each distribution and the name of the base image. Runs with no network. Empties the host's file cache before every timing, which needs root and affects the whole host. Saves each package as it is measured and continues an unfinished run. |
| `capture` | yes | Plan and capture checkpoints into `pipeline/out/<flavor>`. Runs a privileged container. Fails if no manifest is produced, then copies the catalogue to `catalogues/<flavor>.json`. |
| `worker-base` | no | Build the base image the worker runs on: gVisor and the root filesystem. It does not contain the checkpoints and does not need a capture first. |
| `worker-image` | no | Build the worker image on top of the base. This is a Go build and takes seconds. Builds the base first if it is missing. |
| `generation` | yes | Run `capture`, `worker-base` and `worker-image` in order. `docker compose` then mounts `pipeline/out/<flavor>/checkpoints` and `manifest.json` into the worker. |
| `clean-artifacts` | no | Delete captured checkpoints and the manifest for the flavor. |

To redeploy a worker code change without capturing again, run `make worker-image` alone, then recreate the container.

## Run targets

These targets wrap Docker Compose. See [Run the stack locally](/docs/contributing/run-the-stack) and [Deploy with TLS](/docs/contributing/deploy-with-tls).

| Target | What it does |
| --- | --- |
| `run-local` | Start NGINX, the router and a worker with `docker-compose.yml` plus `docker-compose.local.yml` (plaintext on port 50051). |
| `run-prod` | Same, with `docker-compose.prod.yml` (TLS on port 443). |
| `run-local-instrumented` | `run-local` with `docker-compose.observability.yml` last, which adds the private collector and enables trace and metric export. Requires `GRAFANA_OTLP_ENDPOINT` and `GRAFANA_OTLP_AUTH`. See [View traces in Grafana](/docs/contributing/view-traces). |
| `run-prod-instrumented` | `run-prod` with `docker-compose.observability.yml` last to export traces and metrics. Like `run-prod`, it omits `docker-compose.auth.yml`; see [Deploy with TLS](/docs/contributing/deploy-with-tls). |
| `shutdown` | Stop the containers with `docker compose down --remove-orphans`. This also removes the trace collector. |

## Documentation targets

The documentation site has its own targets in the root Makefile:

| Target | What it does |
| --- | --- |
| `docs-install` | Install the documentation site's npm dependencies (`npm ci`). Needs Node 20 or newer. |
| `docs-tools` | Install `protoc-gen-doc`, the generator behind the protobuf reference page. |
| `docs-protos` | Regenerate the protobuf reference page (`architecture/protos`) from `protos/*.proto`. Needs `protoc` and `protoc-gen-doc` on your `PATH`. |
| `docs-build` | Build the static site. Fails on any broken link or anchor. |
| `docs-start` | Run the site with live reload. |
| `docs-serve` | Build the site, then serve the result locally. |

## See also

- [Configuration reference](/docs/contributing/configuration-reference)
- [Build checkpoints](/docs/contributing/build-checkpoints)
- [Run the stack locally](/docs/contributing/run-the-stack)
