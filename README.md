# NivritCore

[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.14-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-005571?logo=fastapi&logoColor=white)
![gVisor](https://img.shields.io/badge/sandbox-gVisor-orange.svg)

A self-hosted code execution service for AI applications. It runs Python, JavaScript, and Bash in gVisor containers and exposes an HTTP API for submitting code, fetching results, and transferring files.

The gateway chooses a `workspace_id` for persistent SSD storage and a `session_id` for each ordered stream of commands. The first run or file operation creates both as needed. Sessions in a workspace share all files, skills and quotas. Use a different workspace for each isolation boundary.

- Runs code under gVisor with no network access
- Enforces disk and inode limits with Linux project quotas
- Durable PostgreSQL queue with idempotent runs and multiple workers
- REST API plus LLM tool definitions from `GET /api/v1/tools`

## Quick start

Use a dedicated Linux host with Docker Engine, Docker Compose, and gVisor registered as the `runsc` runtime. Provision a quota-enabled SSD and a fresh PostgreSQL database before first use. Preserve the previous database and object storage separately. R2 is optional for exports and skill imports. [gVisor setup](https://gvisor.dev/docs/user_guide/quick_start/docker/) · [Host and storage configuration](deploy/README.md#configuration)

```sh
cp .env.example .env
# Set DATABASE_URL, GATEWAY_TOKENS, in .env and provision WORK_ROOT per the deployment guide
# Generate secrets with: python3 -c 'import secrets; print(secrets.token_urlsafe(32))'

docker compose -f docker-compose.migrate.yml run --rm migrate
docker compose -f docker-compose.api.yml up -d --build
docker compose -f docker-compose.worker.yml up -d --build

curl -fsS http://127.0.0.1:8000/health
```

## Run a program

Open the [interactive API docs](http://127.0.0.1:8000/docs) and enter a gateway token. Send the request below to `POST /api/v1/workspaces/project-42/sessions/first/runs` with a unique `Idempotency-Key` header. To start a second session on the same files, use `/api/v1/workspaces/project-42/sessions/second/runs`.

```json
{
  "language": "python",
  "code": "from pathlib import Path\nPath('hello.txt').write_text('Hello from NivritCore!\\n')"
}
```

Poll the operation URL returned in `Location`. Once the run succeeds, submit a file operation with `{"kind":"get","path":"hello.txt"}` and poll its operation URL. Use the object reference in `result.file` to download `hello.txt` from the S3-compatible bucket using the backend's storage credentials.

[Full curl example](docs/API.md#generate-and-download-a-file)

## Documentation

| Guide | Contents |
| --- | --- |
| [API guide](docs/API.md) | Authentication, run results, file transfers, tool calling |
| [Deployment guide](deploy/README.md) | Configuration, nginx, Cloudflare Tunnel, testing a running stack |
| [Security](docs/SECURITY.md) | Isolation model and private vulnerability reporting |

## CI and releases

- Unit tests run on pull requests and pushes to `main`.
- Push a `v*` tag such as `v0.6.4` to build and publish only `nivritcore-api` and `nivritcore-worker` to GHCR. Keep the current sandbox version when it remains compatible.
- When sandbox inputs change, push a dedicated tag such as `sandbox-v0.6.5`. This publishes only `nivritcore-sandbox:v0.6.5` and `:latest`. Choose a fresh image version to avoid overwriting an existing release.
- Both workflows run PostgreSQL tests and validate Compose. The sandbox workflow also tests the candidate digest with a local test worker, gVisor and ext4 project quotas on amd64 before publishing the tags.
- To include `linux/arm64` on future releases, set the repository variable `BUILD_ARM64` to `true` under Settings → Secrets and variables → Actions → Variables before pushing the tag.
- After the first release, make each package public once under Settings → Packages → package → Change visibility. Private packages require a `read:packages` token to pull.
- Run the live artifact and benchmark suites on a disposable full stack before deployment.

## Contributing

Contributions are welcome. Open an issue before a large change, keep changes small, and run `python -m unittest discover -s tests -v` before submitting a pull request. Report security issues privately as described in [docs/SECURITY.md](docs/SECURITY.md).

## License

Apache 2.0 — see [LICENSE](LICENSE).
