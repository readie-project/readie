# e2e

This directory holds the system suite, which runs the installed `readie` SDK
against a real NGINX proxy, router and worker over TLS and checks that a call
succeeds end to end. The component tests replace their neighbors with fakes,
and this suite starts the real services instead.

The suite runs in two modes. The local mode starts its own stack in Docker
Compose. The deployed mode points the same tests at a running deployment.

## Files

| File | Purpose |
| ---- | ------- |
| `test_system.py` | The tests. They read the endpoint from `READIE_E2E_ENDPOINT` and the optional token from `READIE_AUTH_TOKEN`. |
| `run-local.sh` | Builds the local stack, runs the tests, and removes the stack. `make system-test` runs it. |
| `run-deployed.sh` | Runs the tests against a deployment. |
| `compose.yml` | The local stack: NGINX, the router and the worker, in a Compose project with a random name. |
| `nginx.conf` | TLS termination in front of the router. |
| `worker-base.Dockerfile` | The test base image for the worker: the pinned runsc, a small root filesystem with only the executor, and a manifest. |
| `wait_for_worker.py` | Retries a probe call until the router reports a registered worker. |
| `requirements.txt` | Test dependencies. The SDK under test is installed separately. |

## What the tests check

- A round trip: a function returns its result.
- Chunking: an asynchronous call whose payload spans several stream messages
  returns the payload unchanged.
- Sessions: state set by one call in a session is visible to the next call in
  that session, and not to a different session.
- Remote exceptions: an exception raised by the function arrives as
  `RemoteExecutionError` with its type, message, traceback, output, and the
  worker and container IDs.
- Authentication: a call without a token fails with `PermissionDeniedError`, and
  the same call with the token succeeds. This test runs only when
  `READIE_AUTH_TOKEN` is set, and is skipped otherwise.

## The local fixture

The local stack is the fixture. The worker runs on the test base image, which
holds no checkpoints, and the router starts with no catalogue (`CATALOGUE_DIR`
is empty). Every call is therefore a cold start in a new gVisor sandbox. The
fixture does not test checkpoint capture or restore. The worker's real-runsc
tests (`make -C worker test-e2e`) cover those, and they do not run in CI.

## Run the suite locally

Use a Linux/amd64 host with Python 3.12, OpenSSL, Docker, and Docker Compose v2.
The worker runs privileged, as in the main Compose file.

```bash
make system-test
```

The target runs `e2e/run-local.sh`, which does the following:

1. Creates a throwaway certificate authority, a server certificate for
   `localhost`, and a random auth token.
2. Builds the SDK wheel from `pkg/` and installs it in a new virtual environment.
3. Builds the runsc stage of `pipeline/Dockerfile`, the test base image, the
   worker image on that base, and the router image.
4. Starts the stack, waits until the router can place a call, and runs the
   tests.
5. Removes the stack, its volumes and its images.

Reports go to `.build/e2e/`. When a run fails, the script also saves the Compose
status, the service logs and the runsc debug logs there.

| Variable | Default | Effect |
| -------- | ------- | ------ |
| `READIE_E2E_REPORTS` | `.build/e2e` | Directory for reports and failure logs |
| `READIE_E2E_BUILD_NETWORK` | `default` | Docker network for image builds. Set it to `host` if builds cannot use the default bridge. The running services always use their Compose network. |
| `PYTHON` | `python3.12` | Interpreter used to create the virtual environment |

## Run the suite against a deployment

Install the SDK version under test and `e2e/requirements.txt` in a Python 3.12
environment, then run:

```bash
READIE_E2E_ENDPOINT=<host>:<port> e2e/run-deployed.sh
```

The endpoint must serve TLS. If it requires a token, also set
`READIE_AUTH_TOKEN`, and the authentication test checks that a call without the
token is rejected. If `READIE_AUTH_TOKEN` is not set, the calls carry no token
and the authentication test is skipped. Set `READIE_TLS_CA` to a PEM
bundle if the deployment uses a private certificate authority, and set `PYTHON`
if the environment's interpreter is not `python3.12`. The script records the
endpoint and the SDK version in `deployment.txt` in the reports directory.

## CI

| Where | When | SDK under test | Endpoint |
| ----- | ---- | -------------- | -------- |
| `system` job in `ci.yml` | Pull requests to `main`, pushes to `main`, manual runs | Wheel built from the branch | Local fixture |
| `system-tests.yml` | Daily, and manual runs from `main` | Latest release on PyPI, or the version given to a manual run | `system-tests` environment |
| `system` job in `publish.yml` | Each GitHub release, before the PyPI upload | Release wheel | `system-tests` environment |

The two deployed runs read the endpoint from the `READIE_E2E_ENDPOINT` variable
and the optional token from the `READIE_AUTH_TOKEN` secret of the `system-tests`
GitHub environment. Point them at a trusted deployment that serves TLS, and
restrict the environment to the default branch and release tags. Set the secret
only if the deployment requires a token.

### Publish when the deployment is down

A release is not published to PyPI unless the deployed run passes. If the
deployment was down temporarily, bring it back up and select **Re-run failed
jobs** on the workflow run. The run tests the same wheel again and publishes it if the
tests pass.

If the deployment cannot be brought back up and the release must go out,
publish it without the deployed run:

1. Open **Actions**, select **Publish pkg to PyPI**, and select **Run workflow**.
2. Select the release tag, for example `v1.2.3`, in the ref list. A branch fails
   the version check.
3. Select the **Publish without the deployed system tests** check box, and run
   the workflow.

The run skips the deployed tests and publishes the wheel built from the tag. A
failed deployed run still blocks publication. Only a run that is skipped on
purpose lets a release through.
