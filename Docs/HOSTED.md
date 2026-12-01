# Oasis hosted workspace

## First evaluation

Sign in with GitHub to create an Oasis account. Install the Oasis GitHub App on the repositories you want to connect. Refresh **Repositories**, choose a repository, and select **Connect repository**.

If a runner profile is pending, select **Request runner review**. An Oasis administrator will see the request in the deployment's review queue. After approval, choose the profile and check the pinned commit and time limit before selecting **Queue evaluation**.

Follow execution in **Runs**. Oasis shows module and mutation counts as the worker discovers and processes them. An estimate appears when there are enough recent measured samples. The workflow continues while the tab is closed. Sign in again to recover saved history after a session expires. Finished results include the assertion score and a downloadable CSV. The displayed run must match its requested repository and commit, and the worker's CSV digest must pass verification.

```mermaid
flowchart LR
  A[GitHub sign-in] --> B[Select installed repository]
  B --> C{Approved worker profile}
  C -->|Pending| D[Request runner review]
  D --> E[Administrator pins source and limits]
  E --> C
  C -->|Ready| F[Queue evaluation]
  F --> G[Private Graftcode Gateway]
  G --> H[Bounded mutation worker]
  H --> I[Measured progress and verified CSV]
```

## Administrator setup

1. Register a dedicated GitHub App with a callback of `https://<oasis-host>/auth/github/callback`. Enable expiring user tokens. Give the app repository metadata read access and install it only on selected repositories. The web service needs the GitHub App client ID and client secret. It lists the repositories visible to both the signed-in account and the app installation.
2. Place the GitHub secret and the Graftcode tool token in separate service-owned files with mode `0600`. Place the settings below in another private file. Use an independent durable volume for `data_dir`. The example is illustrative.
3. Build the Signal frontend with `npm --prefix frontend ci` and `npm --prefix frontend run build`. Install the Oasis hosted dependencies with `uv sync --locked --extra hosted`. Provision Graftcode Gateway using [the worker guide](GRAFTCODE.md) and the Linux image from the same source revision.
4. Start `uv run --locked --extra hosted oasis-hosted --config /opt/oasis/web.json --port 8765`. Run one process against each workspace journal. Put an HTTPS reverse proxy in front of the loopback web port. Retain the original host header. Expose the workspace and GitHub callback through that proxy and keep the Gateway private.
5. Check `/healthz` for the web service and `/readyz` for its Gateway connection. Keep the Graftcode listener accessible only by the portal through the private service path. An unavailable Gateway leaves runs waiting for the configured worker.

```json
{
  "origin": "https://oasis.example.com",
  "data_dir": "/var/lib/oasis-workspace",
  "github_app": "oasis-workspace",
  "github_client_id": "<GitHub App client ID>",
  "github_secret_file": "/opt/oasis/github-client-secret",
  "gateway_endpoint": "http://127.0.0.1:16411/mcp",
  "gateway_token_file": "/opt/oasis/gateway-token",
  "profiles": [
    {
      "repository_id": "123456789",
      "revision": "0123456789abcdef0123456789abcdef01234567",
      "preset": "repo-infra-v1",
      "name": "Reviewed infrastructure tests",
      "budget_seconds": 14400
    }
  ]
}
```

Use `profiles: []` while the first runner profiles are under review. List requests with `oasis-hosted --config /opt/oasis/web.json --list-runner-requests`. Use the repository's verified immutable GitHub ID and a full reviewed commit to provision a matching worker profile for each approved request. Stage the source bundle separately from the cloud and GitHub credentials. Mount it read-only and run the isolated worker with a fixed Terraform/OpenTofu engine version, a reviewed test directory and operator list, and resource limits. Use a new profile identifier for a changed revision.

The initial hosted worker supports reviewed provider-free plan tests and local modules. A small workspace uses one dedicated worker. GitHub authorization and the repository connection establish which repositories a user may see and request. The approved worker profile defines which pinned source is allowed to execute. A standalone Oasis CLI and local Signal installation are available for other supported local workflows.

Set a mutant cap that leaves room for every discovered module to run its baseline. If the cap skips eligible mutations or an entire module, Oasis records the run without a verified report. Review the profile scope and limit before submitting a new run.

## Pilot acceptance

- Sign in with two real GitHub accounts. Verify each sees its permitted installations, and only the requesting account can cancel its run or read its result. Remove a repository from the app installation and repeat a read and a submission.
- Queue one short evaluation on an approved repository. Record the run ID, close the tab, and sign in again to open the same run. Confirm real stage transitions, verify the CSV checksum, and run the cancellation path.
- Run a representative multi-hour suite on the chosen VM before publishing the maximum runtime as a product promise. Keep the elapsed time, configured time limit, progress observed, and outcome from the actual host.
- Stop and restart each service independently. Restore both the workspace and worker volumes from a consistent backup and verify exact receipt readback. Roll back the app, the worker image, and their compatible configuration together. Keep application logs free of GitHub tokens and request bodies.

An interrupted worker pauses further launches when it cannot confirm cleanup. Pause new submissions, stop the old isolated worker, and preserve its state for review. Confirm its processes and disposable source are gone before provisioning a fresh worker state. Reconcile outstanding requests against the saved history before retrying any of them.
