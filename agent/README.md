# Star Dream Archive — External Crawler Node Agent

The `sd-agent` package runs on external Docker hosts to claim crawl tasks from a Star Dream Archive control plane, launch isolated `browsertrix-crawler` containers, stream uploaded WACZ files directly to presigned S3 URLs via a local SigV4 gateway, and relay crawl progress back to the control plane.

## Quick Setup

1. Create a node in the control plane (**Admin → Crawler Nodes**) and copy the one-time `SD_REGISTRATION_CODE`.
2. Copy `.env.example` to `.env` and fill in `SD_MAIN_URL` and `SD_REGISTRATION_CODE`:

   ```bash
   cp .env.example .env
   ```

3. Pull the crawler image. The agent does not download it, and crawls fail without it:

   ```bash
   docker pull docker.io/webrecorder/browsertrix-crawler:latest
   ```

4. Start the agent stack:

   ```bash
   docker compose up -d --build
   ```

   The install package has no Dockerfile. Load its agent image with `docker load` and use `--no-build` instead.

   On first boot, `agent` exchanges `SD_REGISTRATION_CODE` for a permanent node bearer token stored in `/data/node-token` (`0600` permissions). After registration succeeds, `SD_REGISTRATION_CODE` is no longer needed.

## Optional Host Firewall (LAN & Metadata Isolation)

Crawler containers fetch untrusted web pages. To block crawler containers on the `sd-crawl` bridge (`br-sd-crawl`) from reaching private RFC1918 networks, services on the host itself, or cloud instance metadata (`169.254.169.254`), you can optionally install `iptables` rules in `DOCKER-USER` and `INPUT` on a Linux host (requires `root` privileges). DNS (port 53) stays open so that a resolver on the LAN keeps working:

```bash
sudo ./scripts/firewall.sh --install
```

To preview rules without applying them, run `./scripts/firewall.sh --install --dry-run`. To remove the rules later, run `sudo ./scripts/firewall.sh --remove`.

Run the script with `--install` again after upgrading the agent. Rules installed by an older version block port 6380, which crawlers need for deduplication. A crawl that cannot reach the port within 90 seconds starts over without deduplication, and the agent logs an error.

## Deduplication

When a workflow uses deduplication, its crawler asks the agent which content is already stored. The agent forwards these read-only lookups to the control plane. It listens for crawlers on port 6380 (`SD_DEDUPE_PORT`). Do not publish this port on the host. If you change it, pass the same value to the firewall script, for example `sudo SD_DEDUPE_PORT=6390 ./scripts/firewall.sh --install`.

If a lookup fails, the content is stored in full and the crawl continues. An agent from before this feature also keeps crawling and stores everything in full. Upgrade it with `docker compose up -d --build` to use deduplication.

## Security Model

- **Zero S3 credentials on the node**: The node and its crawler containers never receive S3 access keys. Crawlers authenticate to the local SigV4 gateway (`http://agent:9000/sd/`) using per-task ephemeral keys. For every `PUT` / `UploadPart`, the gateway requests a time-limited, single-key presigned URL from `/api/agent/tasks/{id}/uploads` and streams the payload directly to S3. `GET` is restricted solely to the task's `profileKey`; `DELETE` and `ListBucket` return `403 AccessDenied`.
- **Transport security**: `SD_MAIN_URL` must use `https://` unless `SD_AGENT_ALLOW_INSECURE=1` is explicitly set for local development.
- **Image & CLI argument allowlists**: `crawlerImage` must match `SD_IMAGE_ALLOWLIST` (default `docker.io/webrecorder/browsertrix-crawler:*`). Task CLI flags are constructed exclusively from an explicit structured argument allowlist (`workers`, `sizeLimit`, `timeLimit`, `maxPageLimit`, etc.), rejecting shell metacharacters, arbitrary flags, and host volume mounts.
- **Container & socket isolation**: Crawler containers run on the `sd-crawl` network with `no-new-privileges:true`, CPU/memory limits, and a per-task Docker volume only. The agent accesses Docker through `tecnativa/docker-socket-proxy` with `EXEC`, `SECRETS`, `SWARM`, and `SYSTEM` disabled.
- **Crash recovery** — The agent persists active tasks and sequence counters in `/data/tasks/{task_id}.json`. Recovery matches both `sd.task_id` and `sd.lease_id`. A paused task can resume from its volume. A missing container for a running task is reported as a failure.

## Lease and recovery limits

Each node supports 1–16 slots, one Redis database per slot. Keep the configured slot count in sync with `SD_SLOTS`. A retry uses a new lease and a separate volume. A slot stays occupied while the agent retries a failed container removal or Redis cleanup.

An assignment must be acknowledged before both the ACK deadline and the lease expiry. The agent serializes numbered reports per lease. Heartbeats renew acknowledged work independently and must identify the exact lease. The local watchdog measures time from request submission and rejects late successes. The control plane evaluates deadlines with its UTC clock. Keep API and worker clocks synchronized.

Offline grace delays reassignment. It does not extend an expired lease. The agent can request a stop only while it is running and can reach Docker. A suspended agent, delayed Docker call or previously issued S3 URL can outlive a lease. These leases provide coordination without strict fencing. Object size and reported hash format are checked before registration. Content verification is a separate background job.

The scheduler uses `PAUSED_CRAWL_LIMIT_MINUTES` (default 10080) to request a stop after a pause. If the container has already exited, the agent acknowledges the stop from the saved task. The control plane keeps the last progress counters and records `stopped_pause_expired` on a successful response. A node that never acknowledges a stop can still fail under the lease and offline rules.

If the control plane is briefly unreachable, for example during an upgrade, the agent keeps the crawl running and retries its reports until the lease expires (60 seconds by default). After that it removes the container and the control plane requeues the crawl.

## Recovering completion

On assignment the control plane pins the filename template to the lease. Agent
filenames include a timestamp and an attempt suffix such as `-a2.wacz`. A
pause can publish a segment before the final callback. Keep all segments and
match each absolute callback URL or relative object key to the assigned prefix.
An attempt suffix reduces retry collisions. It cannot revoke outstanding PUTs
or guarantee distinct timestamps within a single attempt.

The opt-in test `scripts/sd-dev/verify_agent_capture.py` uses an inspected,
locally cached Browsertrix image ID in `SD_TEST_CRAWLER_IMAGE`, Docker Desktop,
and loopback test MongoDB and MinIO. The isolated crawler has no external
network. A stdio bridge transports the crawler's original signed TCP traffic to
the loopback gateway. The test checks both WACZ segments in MinIO, searches
the indexed pages and opens the portal's deep links with ReplayWeb.page
in a separate offline browser using a local replay manifest. The Docker control
client, progress relay and quota checks are test doubles.

A second test closes a loopback HTTP listener, waits for lease expiry, offline
grace and retry delay, then races two claims for a second node. The queue
checks both the due time and the observed attempt on claim. Late completion
and file reports from the old lease are rejected. Physical worker termination
and full cluster failover still require separate verification.

The control plane stores the result and final sequence together in `finishing` and clears the task lease. A worker checks for interrupted completions every 15 seconds. It uses the saved completion ID to guard counter updates and webhook creation. Failed and canceled crawls retain a temporary file list until accounting and delayed deletion have been scheduled. The cleanup worker checks the file reference again after the presigned URL grace period.

An accepted sequence alone cannot confirm every side effect. A worker can repeat profile, page or collection processing after interruption. Check the delivery log before manually retrying an ambiguous webhook send. For a task stuck in `finishing`, look for `sd_agent_finish_recovery_failed` and compare the task's `finish.id` and `finish.leaseId` with the crawl's `sdFinishId` and `sdLeaseId`. Resolve ownership or file reference discrepancies before retrying.
