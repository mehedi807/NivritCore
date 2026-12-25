# Deployment guide

## Configuration

Start with a dedicated Linux host with at least two vCPUs, 2 GB of RAM, and 4 GB of swap on SSD. Install Docker Engine and Compose, then register the gVisor `runsc` runtime. [gVisor installation for Docker](https://gvisor.dev/docs/user_guide/quick_start/docker/)

### Provisioning a host

Before the first deploy, prepare the host: allow only port 22 (SSH) in `ufw`, install `fail2ban`, create `/opt/nivritcore` for the deploy user, and on worker hosts also register gVisor and create `/var/lib/nivritcore`. The deploy user needs passwordless sudo.

### Database

`DATABASE_URL` points at any PostgreSQL server reachable over the network with SSL, whether managed or self-hosted. Use the form `postgresql+asyncpg://user:password@host:5432/database?ssl=require`. Loopback hosts (`localhost`, `127.0.0.1`, `::1`) do not require SSL; every other host requires SSL, and `?ssl=require` is honored explicitly.

The API opens one additional PostgreSQL connection per API process to listen for operation completion notifications. Use a direct PostgreSQL endpoint or a connection pooler in session mode. The API reconnects after interruptions, and operation status requests still check the database at their wait deadline while notifications are unavailable.

Copy `.env.example` to `.env`. Set `DATABASE_URL` and pair each application ID with its own token in `GATEWAY_TOKENS`. Keep the application ID when rotating its token so it retains access to its conversations.

Configure a dedicated, private, unversioned S3-compatible bucket. Set the same `S3_ENDPOINT_URL` and `S3_BUCKET` on the API and worker. The worker requires credentials scoped to listing, reading, writing, and deleting objects in that bucket. For Cloudflare R2, use the endpoint `https://<account-id>.r2.cloudflarestorage.com`, region `auto`, and a bucket-scoped Object Read & Write token. The trusted AI backend uses its existing storage credentials to read objects using the returned bucket and key. Set `TRANSFER_HOSTS` to a JSON array of the exact public HTTPS hostnames used for file imports. [R2 API tokens](https://developers.cloudflare.com/r2/api/tokens/)

Run the three role commands in order: migrations once, then the API, then the worker. The worker role runs `sandbox-check` before starting the worker. When upgrading an existing stack, use the same role commands with `--build` and `--remove-orphans` if the previous API container still holds the port.

```sh
docker compose -f docker-compose.migrate.yml run --rm migrate
docker compose -f docker-compose.api.yml up -d --build
docker compose -f docker-compose.worker.yml up -d --build
```

Set `WORK_ROOT` to an absolute staging path on the Docker host. Allow for approximately twice `MAX_SAVED_BYTES` per worker slot, plus space for PostgreSQL and container images. Consider a separate staging filesystem if the disk is shared with other services.

| Setting | Default |
| --- | --- |
| `HOST_PORT` | 8000 on loopback |
| `WORK_ROOT` | `/var/lib/nivritcore` |
| `MAX_RUN_SECONDS` | 300 |
| `MAX_WAIT_SECONDS` | 60 (allowed range 1–110) |
| `MAX_FILE_BYTES` | 200,000,000 |
| `MAX_SAVED_BYTES` | 500,000,000 per conversation |
| `MAX_SAVED_FILES` | 2,048 per conversation |
| `TOTAL_WORKER_SLOTS` | 1 slot shared by code runs and file operations across all workers |
| `PER_WORKER_SLOTS` | 1 concurrent slot per worker process |
| `WORKER_HEARTBEAT_SECONDS` | 5 |
| `WORKER_STALE_SECONDS` | 60 |
| `MAX_QUEUED_PER_CONVERSATION` | 8 waiting operations |
| `RETENTION_DAYS` | 30 |
| `SANDBOX_MEMORY_BYTES` | 1 GiB with container swap disabled |
| `SANDBOX_SCRATCH_BYTES` | 128,000,000 |
| `SANDBOX_CPUS` | 1 vCPU |
| `SANDBOX_PROCESSES` | 64 |
| `SANDBOX_IDLE_SECONDS` | 600 |
| `MAX_OUTPUT_BYTES` | 65,536 per output stream |
| `TRANSFER_TIMEOUT_SECONDS` | 60 |

The worker keeps each conversation's container alive between operations and reserves it to that worker. Local files are uploaded on explicit delivery requests and checkpointed to object storage before idle shutdown after `SANDBOX_IDLE_SECONDS` or eviction. A new conversation evicts the least recently used idle sandbox when the worker already holds `PER_WORKER_SLOTS` sandboxes. When a conversation opens a fresh container, its last checkpoint is restored from object storage. Budget CPU, memory, and staging space for up to `PER_WORKER_SLOTS` live sandboxes per worker.

## Multi-VPS deployment

Run each role with its own Compose file: `docker-compose.migrate.yml` runs `alembic upgrade head` once before the API or workers start, `docker-compose.api.yml` runs the API, and `docker-compose.worker.yml` runs `sandbox-check` and the worker with the Docker socket and gVisor. Run migrations once before deploying the API or worker. For the upgrade to local workspaces, drain operations and stop the old workers before starting the new API and workers. Deploy the API and worker from the same release, set `NIVRITCORE_SANDBOX_IMAGE` to a compatible independently published sandbox image, and adapt the client tool integration to the new file operation contracts.

Point every host at the same external PostgreSQL server via `DATABASE_URL` and configure the same S3 endpoint and bucket on the API and workers. Workers register in the `workers` table and send heartbeats; they claim operations directly from PostgreSQL, so no load balancer is needed in front of workers. Put your gateway or reverse proxy in front of the API and point it at the API URL.

## Reverse proxies

Keep NivritCore bound to loopback and give the reverse proxy a DNS name. Your application uses the proxy's HTTPS URL for both submitting and polling operations.

### nginx

Install [nginx.conf](nginx.conf) as a site on the same host. Replace the hostname and certificate paths, then validate the configuration with `nginx -t` before reloading nginx. Set the port in `proxy_pass` to match `HOST_PORT` if it differs from 8000. Use `https://sandbox.example.com/health` to verify connectivity.

The supplied `proxy_read_timeout 70s` allows the default 60-second operation status wait. If you increase `MAX_WAIT_SECONDS`, adjust the proxy read timeout to allow the full wait plus time for the database checks and response.

[nginx HTTP proxy documentation](https://nginx.org/en/docs/http/ngx_http_proxy_module.html)

### Cloudflare Tunnel

Create a named tunnel and map the public DNS hostname to it. For a locally managed tunnel, place [cloudflared.yml](cloudflared.yml) in the tunnel configuration directory and replace the hostname, tunnel UUID and credentials path. For a dashboard-managed tunnel, use the same hostname and `http://127.0.0.1:8000` as its local origin. Run `cloudflared` on the NivritCore host and bypass caching for this hostname. Verify `https://sandbox.example.com/health`.

The submission request returns once the operation is recorded in PostgreSQL. Use the [operation status endpoint](../docs/API.md#waiting-for-an-operation) with `wait=55` and follow `Retry-After` while the worker continues running the program. Cloudflare's default proxy read timeout is 125 seconds. Keep the configured wait and client timeout within the applicable proxy limits.

[Cloudflare Tunnel routing](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/routing-to-tunnel/) · [Cloudflare proxy connection limits](https://developers.cloudflare.com/fundamentals/reference/connection-limits/)

## Test your installation

From the project root, run the unit tests with `python -m unittest discover -s tests -v`. Then export `NIVRITCORE_TEST_GATEWAY_TOKEN` with a configured gateway token and run the live fixture suite against the deployed API. Set `S3_ENDPOINT_URL` and `S3_REGION` to match the deployment, and configure storage credentials with read access using the SDK's standard `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` environment variables. An optional `NIVRITCORE_TEST_SECOND_GATEWAY_TOKEN` checks access with a different application's token.

To include the PostgreSQL notification integration tests, set `NIVRITCORE_TEST_DATABASE_URL` to a disposable PostgreSQL database that has been migrated with `alembic upgrade head`. The CI workflow runs these tests against its own PostgreSQL service. The live suite uses 55-second status waits by default. Pass `--wait-seconds` to test a server with a lower maximum.

```sh
python3 tests/live.py --url http://127.0.0.1:8000 --capacity --limits
python3 tests/live.py --url http://127.0.0.1:8000 --startup
python3 tests/live.py --url https://nginx.example.com --long-run
python3 tests/live.py --url https://tunnel.example.com --long-run
```

`--capacity` assumes `TOTAL_WORKER_SLOTS=1` and `PER_WORKER_SLOTS=1`. Use `--long-run` to check that a 295-second operation can complete through the proxy. The live tests also close a submission connection before reading its response, then retry with the same key and check that the program ran once. To test imports, set `NIVRITCORE_TEST_DOWNLOAD_URL` to a presigned URL for a file containing `uploaded\n`. The suite reads imported files locally and checks explicit file delivery from object storage.

Use `--keep` to leave a conversation. Record its ID and wait for the sandbox idle checkpoint to complete before restarting the API and worker. Then run `python3 tests/live.py --url <endpoint> --resume <conversation-id>`. Changes after the last checkpoint may be lost on an unexpected worker or host failure. Delete the conversation when finished. For expiry, set `last_used_at` on a disposable test conversation to a date past the retention cutoff, then verify that the API returns `410 conversation_expired` and the worker has deleted its prefix from the bucket.

The rendering test compares decoded video frames and rasterized PDF pages with reference images. It also checks Arabic joining and direction and the formation of Bengali and Devanagari glyph clusters. The video sample is a two-second 1280×720 clip encoded at 30 fps. The test prints the encoding time. Record the host specifications alongside the timing. With `--startup`, the suite checks that code begins within five seconds of submission after writing into a workspace holding a 90 MB file and within one second on the next run in the same conversation.

Check release images for current Debian and PyPI packages. Keep the license notices included by the Debian packages and Python distributions. Record the chosen base image, the resolved package versions, and applicable corresponding-source locations when distributing images. The sandbox image uses pypdf and Poppler for PDF work.
