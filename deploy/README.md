# Deployment guide

## Configuration

Start with a dedicated Linux host with at least two vCPUs, 2 GB of RAM, and 4 GB of swap on SSD. Install Docker Engine and Compose, then register the gVisor `runsc` runtime. [gVisor installation for Docker](https://gvisor.dev/docs/user_guide/quick_start/docker/)

### Provisioning a host

Before the first deploy, prepare the host: allow only port 22 (SSH) in `ufw`, install `fail2ban`, create `/opt/nivritcore` for the deploy user, and on worker hosts also register gVisor and create `/var/lib/nivritcore`. The deploy user needs passwordless sudo.

### Persistent storage

Use a dedicated local ext4 SSD filesystem mounted at `WORK_ROOT` (default `/var/lib/nivritcore`) with `project` and `quota` features and the `prjquota,nodev,nosuid,noexec` mount options. Provision the filesystem explicitly before starting the worker. Use Linux 5.14+ on amd64 or arm64 with `quotactl_fd` and Docker supporting this syscall for the trusted worker with `CAP_SYS_ADMIN`. See [Linux quota API](https://man7.org/linux/man-pages/man2/quotactl.2.html) and [Docker seccomp profile](https://github.com/moby/profiles/blob/main/seccomp/default.json).

Run the following once as root on each newly provisioned worker. Preserve `host-id` with its filesystem for the life of the assignment. Never clone it to another host or regenerate it for an existing workspace tree. Reserve project IDs from 9999 upward for this deployment. Keep one worker process per host. The root and both subdirectories must be operator-controlled.

```sh
set -eu
root=${WORK_ROOT:-/var/lib/nivritcore}
findmnt -T "$root" -o SOURCE,FSTYPE,OPTIONS
test "$(findmnt -n -T "$root" -o FSTYPE)" = ext4
findmnt -n -T "$root" -o OPTIONS | grep -Eq '(^|,)prjquota(,|$)'
install -d -m 0700 "$root" "$root/workspaces" "$root/runtime"
if [ ! -e "$root/host-id" ]; then
  test -z "$(ls -A "$root/workspaces")"
  (umask 077 && cat /proc/sys/kernel/random/uuid > "$root/host-id")
fi
```

The worker uses a disposable probe to confirm block and inode enforcement before registering. Its health check verifies Docker, runsc registration, quota access and a current database heartbeat. A missing or unhealthy host cannot accept new workspaces. Monitor available bytes and inodes, quota errors and startup timings in worker logs. Back up workspace data, permissions, extended attributes, project IDs, limits, host identity and PostgreSQL together. Physical disk recovery and host migration are manual.

### Database

For v0.6.0 drain and stop the old stack. Preserve the previous database and bucket separately. Start with an empty application database. The migration refuses populated earlier deployments, including the previous user-based v0.6 draft. Preserve old worker data separately. Deploy matching API, worker and sandbox builds together.

`DATABASE_URL` points at any PostgreSQL server reachable over the network with SSL, whether managed or self-hosted. Use the form `postgresql+asyncpg://user:password@host:5432/database?ssl=require`. Loopback hosts (`localhost`, `127.0.0.1`, `::1`) do not require SSL; every other host requires SSL, and `?ssl=require` is honored explicitly.

The API opens one additional PostgreSQL connection per API process to listen for operation completion notifications. Use a direct PostgreSQL endpoint or a connection pooler in session mode. The API reconnects after interruptions, and operation status requests still check the database at their wait deadline while notifications are unavailable.

Copy `.env.example` to `.env`. Set `DATABASE_URL` and pair each application ID with its own token in `GATEWAY_TOKENS`. Keep the application ID when rotating its token so it retains access to its sessions.

For optional exports configure a dedicated private unversioned bucket on the worker with `S3_ENDPOINT_URL`, `S3_BUCKET`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY` and write/delete access. For skills set `SKILLS_BUCKET` and grant list/read access. Local operations work with R2 disabled. For Cloudflare R2, use the endpoint `https://<account-id>.r2.cloudflarestorage.com`, region `auto`, and a bucket-scoped Object Read & Write token. The trusted AI backend uses its existing storage credentials to read objects using the returned bucket and key. Set `TRANSFER_HOSTS` to a JSON array of the exact public HTTPS hostnames used for file imports. [R2 API tokens](https://developers.cloudflare.com/r2/api/tokens/)

Run the three role commands in order: migrations once, then the API, then the worker. The worker role runs `sandbox-check` before starting the worker. When upgrading an existing stack, use the same role commands with `--build` and `--remove-orphans` if the previous API container still holds the port.

```sh
docker compose -f docker-compose.migrate.yml run --rm migrate
docker compose -f docker-compose.api.yml up -d --build
docker compose -f docker-compose.worker.yml up -d --build
```

Budget SSD space for persistent workspaces plus concurrent transfers. Hard limits count allocated filesystem blocks (rounded down to KiB for configuration) and all inodes, including directories.

| Setting | Default |
| --- | --- |
| `HOST_PORT` | 8000 on loopback |
| `WORK_ROOT` | `/var/lib/nivritcore` |
| `MAX_RUN_SECONDS` | 300 |
| `MAX_WAIT_SECONDS` | 60 (allowed range 1–110) |
| `MAX_FILE_BYTES` | 200,000,000 |
| `MAX_SAVED_BYTES` | 500,000,000 per workspace |
| `MAX_SAVED_FILES` | 2,048 per workspace |
| `TOTAL_WORKER_SLOTS` | 1 concurrent run across workers |
| `PER_WORKER_SLOTS` | 1 concurrent run per worker |
| `PER_WORKSPACE_SLOTS` | 2 runs, subject to both limits above |
| `MAX_IDLE_CONTAINERS_PER_WORKER` | 1 per worker |
| `MAX_CONCURRENT_FILE_OPERATIONS` | 1 concurrent local file operation per worker |
| `MAX_CONCURRENT_FILE_TRANSFERS` | 1 concurrent transfer job per worker |
| `EXPORT_RETENTION_DAYS` | 1 day |
| `WORKER_HEARTBEAT_SECONDS` | 5 |
| `WORKER_STALE_SECONDS` | 60 |
| `MAX_QUEUED_PER_SESSION` | 8 waiting operations |
| `RETENTION_DAYS` | 30 |
| `SANDBOX_MEMORY_BYTES` | 1 GiB with container swap disabled |
| `SANDBOX_SCRATCH_BYTES` | 128,000,000 |
| `SANDBOX_CPUS` | 1 vCPU |
| `SANDBOX_PROCESSES` | 64 |
| `SANDBOX_IDLE_SECONDS` | 600 |
| `MAX_OUTPUT_BYTES` | 65,536 per output stream |
| `TRANSFER_TIMEOUT_SECONDS` | 60 |

Each workspace can reuse a warm container until idle expiry or eviction. A concurrent run in another session gets a temporary container. Files persist on SSD even if the worker is killed. Termination stops new claims and drains running jobs. Increase the Compose stop grace period if overriding job limits beyond ten minutes. Size RAM for active and idle containers. Keep production execution limits unchanged until benchmarked.

## Multi-VPS deployment

Deploy the API and worker from the same release. Set `NIVRITCORE_SANDBOX_IMAGE` to a compatible sandbox image with its own version tag. Point every host to the same PostgreSQL database. Workers claim work only for their host UUID. Disconnected hosts keep their assignments.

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

Use `--keep`, record the workspace and session IDs, restart the worker, and run `python3 tests/live.py --url <endpoint> --resume <workspace-id> <session-id>`. Remove the test workspace when finished.

### Release checks

On a disposable Linux host with Docker, runsc, sudo and ext4 tools, test the worker with the sandbox image selected for deployment. The script creates a new image file and a temporary PostgreSQL container. It checks restart, concurrency, timeouts, workspace deletion, isolation, quotas and local operation with R2 disabled.

```sh
docker build --target worker -t nivritcore-worker:test .
docker pull "$NIVRITCORE_SANDBOX_IMAGE"
SANDBOX_IMAGE="$NIVRITCORE_SANDBOX_IMAGE" bash tests/runtime.sh
```

For comparison, run the v0.6.0 benchmark script on the same otherwise idle test worker against each release sequentially. Use separate disposable databases and storage, enable R2 for v0.5.8, set `SANDBOX_IDLE_SECONDS=10` for both and keep CPU and memory settings equal. Pass the block device name containing the workspace. Save JSON output for each version and compare repeated samples at 0, 10 and 400 MB. Disk counters are host device deltas and may include unrelated or delayed I/O.

```sh
python tests/benchmark.py v0.5.8 "$DEVICE" --url "$API_URL"
python tests/benchmark.py v0.6.0 "$DEVICE" --url "$API_URL"
```

The rendering test compares decoded video frames and rasterized PDF pages with reference images. It also checks Arabic joining and direction and the formation of Bengali and Devanagari glyph clusters. The video sample is a 30-second 1920×1080 clip encoded at 30 fps. The test prints the encoding time. Record the host specifications alongside the timing. With `--startup`, the suite checks that code begins within five seconds of submission after writing into a workspace holding a 90 MB file and within one second on the next run in the same session.

Check release images for current Debian and PyPI packages. Keep the license notices included by the Debian packages and Python distributions. Record the chosen base image, the resolved package versions, and applicable corresponding-source locations when distributing images. The sandbox image uses pypdf and Poppler for PDF work.
