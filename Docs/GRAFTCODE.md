# Optional private Graftcode worker

This is a separate execution mode, not a requirement for Signal or `oasis run`. Local installs have no Graftcode dependency or account and never fall back from a failed remote call to a local run. The current Signal HTTP server stays loopback-only.

## Scope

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

Run these commands from the environment where Oasis is installed, only when choosing remote mode. The regular CLI and Signal still need no Gateway. Set `REQUEST_ID` to a new 32-character lowercase hexadecimal ID for a new job (for example, `python -c 'import uuid; print(uuid.uuid4().hex)'`); reuse it to retry the same submission. Read `job_id` from the start response and poll `status` for its state. `cancel` requests cancellation; poll again to confirm `cancelled`. The client requires HTTPS except at literal loopback and verifies the returned CSV digest before printing a successful result.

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

Do not run a stop/failure acceptance check on an in-use worker. Release checks on a disposable isolated image must cover discovery, missing/wrong auth, idempotent start, completed baseline and strengthened runs, verified digest, cancellation, restart readback, and a clean local-only wheel run with Gateway absent. Production TLS, ingress deny rules, monitoring, backup, and rollback require a separately approved target and rehearsal.

## Hosted repository profile mode

Provision a separate worker, token, state volume, and bounded disposable runtime mount for each authorized team. Mount the operator's profile JSON and the pinned, self-contained Git bundles read-only, outside both writable mounts. Set `OASIS_REMOTE_TEAM_ID`, `OASIS_REMOTE_PROFILE_FILE`, and `OASIS_REMOTE_BUNDLE_DIR` together; partial or invalid configuration prevents startup, not a fallback to fixtures. The profile describes a reviewed GitHub repository ID, exact commit, bundle SHA-256, and bounded execution options. The GitHub identity/commit association is attested by the operator outside the worker. GitHub credentials, remote clone, and upload-to-execute are not supported. The base image includes Terraform; for an OpenTofu profile, separately provision the pinned native `tofu` binary at `/usr/local/bin/tofu` through your reviewed image inputs or a read-only executable mount.

The worker executes only explicitly approved, offline, provider-free plan tests. Enforce network egress denial, restricted mounts and OS quotas around it; the source policy isn't an arbitrary-code sandbox. Each profile is immutable within a worker generation. Use `start --preset repo-...` with a unique request ID; the receiver still exposes only the four existing methods. Hosted responses add `source` (repository ID, commit, engine) and a `progress` snapshot with selected-module counters, nullable module ETA and optional nullable whole-testing ETA. Estimates are drawn from observed attempts and are not SLAs. No score is published on unverified or incomplete work. Completed results are reverified and exported as redacted CSV plus digest and aggregate summary; private raw logs stay on the worker. Explicit cancellation is only confirmed after cleanup; work is not resumed automatically after restart. A generation retains 128 request IDs; a capacity/uncertain launch fault needs an operator, not a retry under a different ID.
