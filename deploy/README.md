# Deployment guide

## Configuration

Start with a dedicated Linux host with at least two vCPUs, 2 GB of RAM, and 4 GB of swap on SSD. Install Docker Engine and Compose, then register the gVisor `runsc` runtime. [gVisor installation for Docker](https://gvisor.dev/docs/user_guide/quick_start/docker/)

### Provisioning a host

Before the first deploy, run `bash scripts/bootstrap.sh api` on the API host or `bash scripts/bootstrap.sh worker` on a worker host. The script is idempotent, assumes the SSH user has passwordless sudo, and does not write secrets or change SSH settings. It installs Docker, `ufw` allowing only port 22 (SSH), and `fail2ban`; worker hosts also install gVisor. It creates `/opt/nivritcore`, and worker hosts also create `/var/lib/nivritcore`.

### Database

`DATABASE_URL` points at any PostgreSQL server reachable over the network with SSL, whether managed or self-hosted. Use the form `postgresql+asyncpg://user:password@host:5432/database?ssl=require`. Loopback hosts (`localhost`, `127.0.0.1`, `::1`) do not require SSL; every other host requires SSL, and `?ssl=require` is honored explicitly.

Copy `.env.example` to `.env`. Set `DATABASE_URL` and pair each application ID with its own token in `GATEWAY_TOKENS`. Keep the application ID when rotating its token so it retains access to its conversations.

Configure a dedicated, unversioned S3-compatible bucket and scope the credentials to listing, reading, writing, and deleting objects in that bucket. For Cloudflare R2, use the endpoint `https://<account-id>.r2.cloudflarestorage.com`, region `auto`, and a bucket-scoped Object Read & Write token. Set the `S3_*` variables in `.env`. To enable URL transfers, set `TRANSFER_HOSTS` to a JSON array of the exact public HTTPS hostnames your application uses for downloads and uploads. [R2 API tokens](https://developers.cloudflare.com/r2/api/s3/tokens/)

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

The worker keeps each conversation's container alive between runs so the next run starts without restoring files from object storage. Idle containers exit after `SANDBOX_IDLE_SECONDS`. A new conversation evicts the least recently used idle sandbox when the worker already holds `PER_WORKER_SLOTS` sandboxes. When a run lands on a different worker, the conversation's files are restored from object storage into a fresh container. Budget CPU, memory, and staging space for up to `PER_WORKER_SLOTS` live sandboxes per worker.

## Multi-VPS deployment

Run each role with its own Compose file: `docker-compose.migrate.yml` runs `alembic upgrade head` once before the API or workers start, `docker-compose.api.yml` runs the API, and `docker-compose.worker.yml` runs `sandbox-check` and the worker with the Docker socket and gVisor. Run migrations once before deploying the API or worker.

Point every host at the same external PostgreSQL server via `DATABASE_URL` and the same S3 bucket via the `S3_*` settings. Workers register in the `workers` table and send heartbeats; they claim operations directly from PostgreSQL, so no load balancer is needed in front of workers. Put your gateway or reverse proxy in front of the API and point it at the API URL.

## Reverse proxies

Keep NivritCore bound to loopback and give the reverse proxy a DNS name. Your application uses the proxy's HTTPS URL for both submitting and polling operations.

### nginx

Install [nginx.conf](nginx.conf) as a site on the same host. Replace the hostname and certificate paths, then validate the configuration with `nginx -t` before reloading nginx. Set the port in `proxy_pass` to match `HOST_PORT` if it differs from 8000. Use `https://sandbox.example.com/health` to verify connectivity.

[nginx HTTP proxy documentation](https://nginx.org/en/docs/http/ngx_http_proxy_module.html)

### Cloudflare Tunnel

Create a named tunnel and map the public DNS hostname to it. For a locally managed tunnel, place [cloudflared.yml](cloudflared.yml) in the tunnel configuration directory and replace the hostname, tunnel UUID and credentials path. For a dashboard-managed tunnel, use the same hostname and `http://127.0.0.1:8000` as its local origin. Run `cloudflared` on the NivritCore host and bypass caching for this hostname. Verify `https://sandbox.example.com/health`.

The submission request returns once the operation is recorded in PostgreSQL. Poll for the result in separate requests using `Retry-After`. Each poll returns the current status while the worker continues running the program.

[Cloudflare Tunnel routing](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/routing-to-tunnel/) · [Cloudflare proxy connection limits](https://developers.cloudflare.com/fundamentals/reference/connection-limits/)

## Test your installation

From the project root, run the unit tests with `python -m unittest discover -s tests -v`. Then export `NIVRITCORE_TEST_GATEWAY_TOKEN` with a configured gateway token and run the live fixture suite against the deployed API. An optional `NIVRITCORE_TEST_SECOND_GATEWAY_TOKEN` checks access with a different application's token.

```sh
python3 tests/live.py --url http://127.0.0.1:8000 --capacity --limits
python3 tests/live.py --url http://127.0.0.1:8000 --startup
python3 tests/live.py --url https://nginx.example.com --long-run
python3 tests/live.py --url https://tunnel.example.com --long-run
```

`--capacity` assumes `TOTAL_WORKER_SLOTS=1` and `PER_WORKER_SLOTS=1`. Use `--long-run` to check that a 295-second operation can complete through the proxy. The live tests also close a submission connection before reading its response, then retry with the same key and check that the program ran once. To test transfers, set `NIVRITCORE_TEST_DOWNLOAD_URL` to a presigned URL for a file containing `uploaded\n`. Set `NIVRITCORE_TEST_UPLOAD_URL` to a presigned PUT URL and check that the destination contains `UPLOADED\n`.

Use `--keep` to leave a conversation in the test bucket. Record its ID. Restart the API and worker, and then run `python3 tests/live.py --url <endpoint> --resume <conversation-id>`. Repeat after an abrupt service stop in a test deployment. Delete the conversation when finished. For expiry, set `last_used_at` on a disposable test conversation to a date past the retention cutoff, then verify that the API returns `410 conversation_expired` and the worker has deleted its prefix from the bucket.

The rendering test compares decoded video frames and rasterized PDF pages with reference images. It also checks Arabic joining and direction and the formation of Bengali and Devanagari glyph clusters. The video sample is a two-second 1280×720 clip encoded at 30 fps. The test prints the encoding time. Record the host specifications alongside the timing. With `--startup`, the suite checks that code begins within five seconds of submission after restoring a 90 MB file and within one second on the next run in the same conversation.

Check release images for current Debian and PyPI packages. Keep the license notices included by the Debian packages and Python distributions. Record the chosen base image, the resolved package versions, and applicable corresponding-source locations when distributing images. The sandbox image uses pypdf and Poppler for PDF work.
