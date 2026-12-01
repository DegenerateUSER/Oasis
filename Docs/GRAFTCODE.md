# Graftcode execution in Oasis

`oasis run` (also `tfmutate run`) and hosted evaluations require Graftcode. They use separate receivers. Help, read-only preview and standalone Signal do not launch Graftcode. The Signal HTTP server stays loopback-only.

## Required setup for local CLI `run`

Local `run` is supported on **native macOS arm64** with `/usr/bin/sandbox-exec`, Graftcode Gateway **1.5.2 macOS arm64**, and arm64 CPython with a shared `libpython` dylib. This is not support for local Linux, Intel macOS, or Windows evaluation; those invocations fail closed. The hosted Linux ARM64 worker below is separate.

1. Obtain the `gg_macos_arm64.tar.gz` asset from the [official Gateway 1.5.2 release](https://github.com/grft-dev/graftcode-gateway/releases/tag/v1.5.2). Its SHA-256 is `8817e96d31188374e42bc05c33f0a9b4e1aa14b7a10b33e63de107b1bfa2875b`. Verify before extracting and keep `gg` in a user-controlled directory. Oasis also verifies the executable it runs (`739598ea2f00326b4f3420ee8e4ea003a1512d9cf41bb122a57495357ed55237`), not the file name or reported version. Oasis does not install or update Gateway.
2. Export `OASIS_GRAFTCODE_GATEWAY=/absolute/path/to/gg`, or put the verified executable in an absolute `PATH` directory. An explicit path is authoritative, even if it fails.
3. A source/wheel install uses its arm64 CPython shared library by default. Set `OASIS_GRAFTCODE_PYTHON=/absolute/path/to/python3` to choose a different arm64 shared-library CPython. A Nuitka binary needs this explicit external CPython for the small Gateway receiver; the evaluator is still the Oasis binary. That interpreter needs only its standard library, not an editable checkout or a second Oasis install.
4. Install the engine separately. Use a clean committed, **trusted** repository and choose a CSV outside tracked source on a local filesystem that supports hard links and advisory locking (such as APFS). For a bounded example:

   ```sh
   oasis run /path/to/clean/repo --output /path/to/results.csv \
     --operator MUT-RES-002 --test-cmd 'terraform test' \
     --max-mutants 1 --budget-seconds 60 --timeout 10 --init-timeout 10
   ```

The CLI starts a fresh one-shot Gateway. Its fixed Python static receiver requests the evaluation over an inherited anonymous socket and waits for the worker's reply. Gateway receives no repository path, engine command or caller's environment. Analyzer, Vision and vendor model publication are disabled; it runs under a macOS policy denying network access and starts no listener. No account, vendor upload, pre-existing server or raw remote execution endpoint is needed. **The trusted local evaluator itself is not sandboxed**: tests and providers retain the caller's local environment and ordinary permissions. Do not run unreviewed code.

The CLI waits for Gateway exit and receiver acknowledgement, confirms process and source cleanup, then checks and publishes CSV, raw evidence and summary, with the manifest last. `Ctrl+C` before publication requests graceful restoration; the same applies if the Gateway is lost during evaluation. If publication fails, rollback removes only paths created by that invocation; earlier reports are not replaced. Once the verified manifest is linked, the result is committed, even if removing private temporary files later needs attention. A missing, rejected or failed Gateway never triggers a direct engine fallback. An identical completed/checksummed report may be reused, but the reuse request still goes through Graftcode. Reports from the old direct CLI, changed configurations and incomplete/tampered evidence need a new output path.

Jobs lock their Git worktree (even if the output changes) and output directory. Do not edit the target while a job runs. If abrupt termination or unconfirmed cleanup leaves a nonempty `oasis-cli.lock` in the worktree's Git directory, inspect the recorded private job directory, confirm all owned evaluation processes are gone, and reconcile source before clearing the marker. Never clear it while a job or descendant may still be alive. An empty lock file is normal. Cleanup cannot guarantee restoration after force-killing the evaluator, a machine crash, or arbitrary child processes escaping its process group. The CLI never resets the user's worktree automatically.

## Private hosted worker scope

Linux ARM64; one trusted worker, one active job, Gateway 1.5.2, Terraform 1.15.7. The exposed Python receiver has exactly `oasis_start`, `oasis_status`, `oasis_cancel`, and `oasis_result`. It accepts preset IDs and opaque IDs, not source URLs, caller-supplied paths, shell text, cloud providers, or credentials for Terraform. Without hosted configuration, `baseline` and `strengthened` use the same built-in, plan-only Terraform fixture; only the assertions differ. The client is deterministic and doesn't call a model. It speaks MCP over Gateway's HTTP transport without publishing a generated package or uploading schema metadata (`--GSMU=0`).

## Build from a reviewed checkout

Use a dedicated staging directory, not the entire repository, as the image build context. It must contain the files below; do not put credentials, logs, paper archives, or private repo contents there.

| Context input | Origin |
|---|---|
| `Dockerfile`, `launch.py`, `receiver/oasis_receiver.py`, `receiver/pyproject.toml` | `integrations/graftcode/` from the reviewed revision; no `__pycache__` |
| `oasis_tfmutate-*.whl` (exactly one) | `uv build --wheel --out-dir "$CONTEXT"` from the same revision |
| `requirements.txt` | `uv export --locked --no-dev --no-emit-project --no-header --format requirements-txt --output-file "$CONTEXT/requirements.txt"` |
| `gg_linux_arm64.tar.gz` | Public Gateway v1.5.2 Linux ARM64 release archive |
| `terraform_1.15.7_linux_arm64.zip` | Official HashiCorp Linux ARM64 archive |

The Dockerfile pins the base digest, verifies both vendor archive hashes, installs locked Python requirements and **explicitly installs Debian `procps`**. It runs as UID/GID 10000 and verifies the exact `/bin/ps -axo pid=,pgid=,stat=` operation used for descendant cleanup. If `/bin/ps` is missing, not procps, or cannot report process groups, startup and readiness fail. Build one image at a time; use `docker build --platform linux/arm64 -t <reviewed-local-tag> "$CONTEXT"` (or `container build` with the same platform and context). Record the actual image digest and source tree before approval; a mutable tag alone is not a release pin.

## Private runtime contract

- Serve **only POST/DELETE `/mcp`** through authenticated TLS ingress. Deny inbound access to the raw Gateway listener and its other routes (`/run`, `/ws`, Vision, other ports). Do not publish `16411` to the public internet or use the Signal local GUI server as the public endpoint. Leave vendor publication disabled.
- Use a non-root worker, no capabilities, a read-only image, an isolated private network, no cloud credential mounts, and denied outbound networking for the fixed presets. Limit request size/rate and container CPU, memory, PIDs, scratch, and state. Do not relax `/proc` visibility so far that process-group inspection stops working; the probe requires the worker to see its own row.
- Mount private, UID 10000-owned directories: persistent `/var/lib/oasis-worker` and separate writable runtime scratch `/run/oasis-worker` (bounded tmpfs with execution allowed for Gateway's extracted runtimes). The launcher copies the audited receiver there because Gateway explicitly writes bytecode even with `PYTHONDONTWRITEBYTECODE=1`. Clean that tmpfs at container replacement; don't retain it as persistent data.
- Mount a separate writable tmpfs at `/tmp` when running with a read-only root. Gateway 1.5.2 uses `/tmp/gma-python` for module analysis during startup even when `TMPDIR` points to the worker scratch directory.
- Mount `/run/secrets/oasis-worker-token` read-only, owned by UID 10000, mode `0400` or `0600`, containing 32 random bytes encoded as 64 lowercase hex characters. Keep request bodies, including bearer values, out of proxy and Gateway debug logs; do not pass secrets as command-line arguments. Rotate the secret as an operator action. This token controls the worker's jobs and is **not multitenant isolation**.
- Check `launch.py --preflight` before starting and `launch.py --healthcheck` while serving. The latter checks process-group inspection, private directory and token configuration, and the live four-tool MCP contract without starting a Terraform job. Treat interrupted or cleanup-blocked jobs as inconclusive, never successful. Have a backup/restore and retention process for worker state before use by a team.

## Client

Run these commands from the environment where Oasis is installed, only when choosing remote mode. Neither the local CLI receiver nor Signal uses this endpoint. Set `REQUEST_ID` to a new 32-character lowercase hexadecimal ID for a new job (for example, `python -c 'import uuid; print(uuid.uuid4().hex)'`); reuse it to retry the same submission. Read `job_id` from the start response and poll `status` for its state. `cancel` requests cancellation; poll again to confirm `cancelled`. The client requires HTTPS except at literal loopback and verifies the returned CSV digest before printing a successful result.

```sh
python -m tfmutate.graftcode_client --endpoint "$PRIVATE_MCP_URL" --token-file "$TOKEN_FILE" \
  start --preset baseline --request-id "$REQUEST_ID"
python -m tfmutate.graftcode_client --endpoint "$PRIVATE_MCP_URL" --token-file "$TOKEN_FILE" status "$JOB_ID"
python -m tfmutate.graftcode_client --endpoint "$PRIVATE_MCP_URL" --token-file "$TOKEN_FILE" cancel "$JOB_ID"
python -m tfmutate.graftcode_client --endpoint "$PRIVATE_MCP_URL" --token-file "$TOKEN_FILE" result "$JOB_ID"
```

To inspect a completed result in Signal, use new output filenames and extract the exact CSV bytes from the verified result (the optional `jq` tool is only for this export):

```sh
python -m tfmutate.graftcode_client --endpoint "$PRIVATE_MCP_URL" --token-file "$TOKEN_FILE" \
  result "$JOB_ID" > oasis-remote-result.json &&
  jq -ej '.csv' oasis-remote-result.json > oasis-remote-result.csv
```

Open **Import results** in local Signal and upload `oasis-remote-result.csv`. Signal labels it as an upload, not a verified *local* run: the remote client checked the returned digest, but Signal does not have the worker's original manifest or raw logs. Signal never connects to the Gateway and does not receive the token.

Do not run a stop/failure acceptance check on an in-use worker. Release checks on a disposable isolated image must cover discovery, missing/wrong auth, idempotent start, completed baseline and strengthened runs, verified digest, cancellation, and restart readback. Verify independently that standalone Signal still works without Gateway and that CLI `run` refuses to evaluate without it. Production TLS, ingress deny rules, monitoring, backup, and rollback require a separately approved target and rehearsal.

## Hosted repository profile mode

Provision a separate worker, token, state volume, and bounded disposable runtime mount for each authorized team. Mount the operator's profile JSON and the pinned, self-contained Git bundles read-only, outside both writable mounts. Set `OASIS_REMOTE_TEAM_ID`, `OASIS_REMOTE_PROFILE_FILE`, and `OASIS_REMOTE_BUNDLE_DIR` together; partial or invalid configuration prevents startup, not a fallback to fixtures. The profile describes a reviewed GitHub repository ID, exact commit, bundle SHA-256, and bounded execution options. The GitHub identity/commit association is attested by the operator outside the worker. GitHub credentials, remote clone, and upload-to-execute are not supported. The base image includes Terraform; for an OpenTofu profile, separately provision the pinned native `tofu` binary at `/usr/local/bin/tofu` through your reviewed image inputs or a read-only executable mount.

The worker executes only explicitly approved, offline, provider-free plan tests. Enforce network egress denial, restricted mounts and OS quotas around it; the source policy isn't an arbitrary-code sandbox. Each profile is immutable within a worker generation. Use `start --preset repo-...` with a unique request ID; the receiver still exposes only the four existing methods. Hosted responses add `source` (repository ID, commit, engine) and a `progress` snapshot with selected-module counters, nullable module ETA and optional nullable whole-testing ETA. Estimates are drawn from observed attempts and are not SLAs. No score is published on unverified or incomplete work. Completed results are reverified and exported as redacted CSV plus digest and aggregate summary; private raw logs stay on the worker. Explicit cancellation is only confirmed after cleanup; work is not resumed automatically after restart. A generation retains 128 request IDs; a capacity/uncertain launch fault needs an operator, not a retry under a different ID.
