# NivritCore

NivritCore is a self-hosted code execution service for AI applications. It runs Python, JavaScript, and Bash in gVisor containers and exposes an HTTP API for submitting code, fetching results, and transferring files.

Each conversation has a workspace at `/workspace`. Its files persist between runs in S3-compatible storage. Each run starts a fresh process.

## Quick start

Use a dedicated Linux host with Docker Engine, Docker Compose, and gVisor registered as the `runsc` runtime. You’ll also need a PostgreSQL server reachable over the network with SSL (managed or self-hosted) and an S3-compatible bucket. [gVisor setup](https://gvisor.dev/docs/user_guide/quick_start/docker/) · [Host and storage configuration](deploy/README.md#configuration)

Set `DATABASE_URL`, `GATEWAY_TOKENS`, and the `S3_*` settings in `.env`. Point `DATABASE_URL` at any PostgreSQL server reachable over the network with SSL. Generate gateway tokens with `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`.

```sh
docker compose -f docker-compose.migrate.yml run --rm migrate
docker compose -f docker-compose.api.yml up --build -d --wait --wait-timeout 120
docker compose -f docker-compose.worker.yml up --build -d
curl -fsS http://127.0.0.1:8000/health
```

## Run a program

Open the [interactive API docs](http://127.0.0.1:8000/docs) and enter a gateway token. Create a conversation with `POST /api/v1/conversations`. Send the request below to `POST /api/v1/conversations/{id}/runs` with a unique `Idempotency-Key` header.

```json
{
  "language": "python",
  "code": "from pathlib import Path\nPath('hello.txt').write_text('Hello from NivritCore!\\n')"
}
```

Poll the operation URL returned in `Location`. Once the run succeeds, download `hello.txt` from `GET /api/v1/conversations/{id}/file?path=hello.txt`. [Full curl example](docs/API.md#generate-and-download-a-file)

## Documentation

- [API guide](docs/API.md) for authentication, run results, file transfers, and tool calling.
- [Deployment guide](deploy/README.md) for configuration, nginx, Cloudflare Tunnel, and testing a running stack.
- [Security](docs/SECURITY.md) for the isolation model and private vulnerability reporting.

[Apache 2.0](LICENSE)
