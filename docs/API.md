# API guide

Send an `Authorization: Bearer <gateway token>` header with every `/api/v1` request. If your application shares a token across users, check conversation ownership before calling NivritCore.

## Generate and download a file

Set `gateway_token` to the token configured for your application. Create a conversation and assign the returned ID to `conversation_id`.

```sh
api_url=http://127.0.0.1:8000/api/v1
auth="Authorization: Bearer $gateway_token"
curl -fsS -X POST "$api_url/conversations" -H "$auth"
```

Submit a Python run. Reuse the same idempotency key and request body if you need to retry this submission.

```sh
conversation_url="$api_url/conversations/$conversation_id"
request_key=$(python3 -c 'import uuid; print(uuid.uuid4())')
curl -fsS -i -X POST "$conversation_url/runs" \
  -H "$auth" \
  -H "Idempotency-Key: $request_key" \
  -H "Content-Type: application/json" \
  --data '{"language":"python","code":"from pathlib import Path\nPath(\"hello.txt\").write_text(\"Hello from NivritCore!\\n\")"}'
```

Set `operation_id` to the operation ID in the response. Poll until its status is `succeeded` or `failed`. On success, `result.files.created` lists the new workspace files. Submit an explicit file delivery operation for the intended user-facing file.

```sh
curl -fsS "$conversation_url/operations/$operation_id?wait=55" -H "$auth"
```

```sh
request_key=$(python3 -c 'import uuid; print(uuid.uuid4())')
curl -fsS -i -X POST "$conversation_url/file-operations" \
  -H "$auth" \
  -H "Idempotency-Key: $request_key" \
  -H "Content-Type: application/json" \
  --data '{"kind":"get","path":"hello.txt"}'
```

Poll the returned operation URL. The successful `get_file` result contains `result.file` with this shape:

```json
{
  "path": "hello.txt",
  "size": 24,
  "sha256": "<sha256>",
  "url": "https://<account-id>.r2.cloudflarestorage.com/nivritcore/conversations/<conversation-id>/<sha256>"
}
```

The returned URL contains the storage endpoint, bucket, and object key. Your trusted AI backend can use its existing storage credentials to authenticate a GET request to this URL. When using an S3 SDK, extract the bucket and key from the URL and call `GetObject` using the existing storage client. The URL has no embedded signature or expiry. No additional NivritCore request or backend-specific bucket setting is needed after operation completion.

Object references remain usable while the object exists. An edit or removal can cause the previous object to be pruned when the workspace is next checkpointed. Direct storage reads do not extend conversation retention.

## Endpoints

| Method and path | Behavior |
| --- | --- |
| `GET /health` | Check PostgreSQL connectivity |
| `POST /api/v1/conversations` | Create a conversation |
| `GET /api/v1/conversations/{id}` | Read conversation metadata |
| `DELETE /api/v1/conversations/{id}` | Revoke access and queue deletion from object storage |
| `POST /api/v1/conversations/{id}/runs` | Submit `language` (`python`, `node`, or `shell`) and `code`, optionally with `skill_name` and `skill_prefix` |
| `POST /api/v1/conversations/{id}/file-operations` | Submit a file operation |
| `GET /api/v1/conversations/{id}/operations/{op}` | Get the status and result of an operation, optionally waiting for completion |
| `GET /api/v1/conversations/{id}/files` | List current file metadata |
| `GET /api/v1/conversations/{id}/file?path=…` | Look up current file metadata |
| `GET /api/v1/runtime` | List installed runtimes and tool versions across live workers |
| `GET /api/v1/tools` | Retrieve function definitions for tool calling |

Requests for a missing conversation or one owned by another application return `404`. The owning application receives `410 conversation_expired` or `410 conversation_deleted` when applicable.

`GET /api/v1/runtime` returns a JSON object mapping each tool name to its version string across live workers. Its keys are the union of the tools reported by live workers. When versions differ across workers, each tool's value is the minimum version. It returns `503 worker_unavailable` when no live worker is registered.

### Skills

To run with a skill, supply `skill_name` and `skill_prefix` together. The name must be a single valid path component; the prefix must have the format `skills/<skill_uuid>/<version_uuid>/`. NivritCore downloads the bundle from the configured skills bucket using the prefix and stages it at `/workspace/.skills/<skill_name>/`. The bundle must contain `SKILL.md`. Omit both fields when no skill is needed.

```json
{"language":"python","code":"...","skill_name":"pdf","skill_prefix":"skills/00000000-0000-0000-0000-000000000001/00000000-0000-0000-0000-000000000002/"}
```

The calling backend is responsible for resolving names and authorizing access. Skill files count toward workspace limits and an existing conflicting path causes the import to fail.

### Submission and retries

The run and file-operation endpoints require `Idempotency-Key`. The server returns `202 Accepted` for queued or running work and includes an operation URL in `Location`. Resubmitting the same key and body returns the existing operation. Changing the body while reusing the key returns `409`. Follow `Retry-After` when polling or retrying after `503 busy`. Each conversation's queue runs in submission order.

Run results report the exit code when available, stdout, stderr, truncation flags, and `result.files`. Its `created` and `changed` arrays contain path, size and SHA-256 metadata, and its `deleted` array contains relative paths. A program that exits with an error can still keep valid workspace changes. Time, memory, and size limit failures preserve the last committed version of the workspace. If the worker stops before recording a result, the operation ends with `interrupted`. Unexpected worker or host failures may lose workspace changes made since the last checkpoint. Subsequent submissions with the same key return that status.

### Waiting for an operation

The operation status endpoint accepts an optional integer query parameter `wait`, in seconds. Omit it or set it to `0` for an immediate `200 OK` response with the current operation. A positive value waits up to the requested duration, limited by `MAX_WAIT_SECONDS` (60 by default). Invalid values return `422`.

| Response | Meaning |
| --- | --- |
| `200 OK` | With a positive wait, the operation has reached `succeeded` or `failed` and the body contains its result. With a zero wait, the operation may still be active. |
| `202 Accepted` | The wait elapsed and the operation is still `queued` or `running`. The body contains its current status, with `Location` pointing to the operation URL and `Retry-After: 1`. |

Active responses include `Retry-After: 1`. Gateways can request `GET …/operations/{op}?wait=55` using a client timeout longer than 55 seconds. Follow `Retry-After` and repeat the request to the same operation URL while the body status is active. Choose a smaller wait if the server has a lower configured maximum. Stop on a terminal status or a conversation access error. The normal ownership and expiry checks apply throughout the wait, including the ability to monitor a purge operation after its conversation has been deleted or expired. A disconnected request can be retried using the same operation URL.

### File operations

| `kind` | Required fields |
| --- | --- |
| `write` | `path`, `text` |
| `edit` | `path`, `old_text`, `new_text`. The old text must occur exactly once |
| `remove` | `path` |
| `import` | Destination `path` and HTTPS download `url` |
| `list` | None |
| `read` | `path` (UTF-8 text up to 1 MiB) |
| `view` | `path` (image up to 5 MiB) |
| `get` | `path` (deliver a file to the user) |

Successful write, edit, and import operations return `result.file` with path, size and SHA-256, including when its content is unchanged. List returns `result.files` as an array of metadata. Read returns `result.text` and view returns `result.content` encoded as Base64, with `result.encoding` set to `base64`. Only `get` returns a storage URL in `result.file`. The worker checkpoints files before normal idle shutdown or eviction and restores the checkpoint when a conversation opens a new sandbox. The worker accepts import URLs for hosts listed in `TRANSFER_HOSTS`. [Transfer configuration](../deploy/README.md#configuration)

### Tool calling

When adapting `GET /api/v1/tools` to a model provider, attach the conversation ID and gateway token in your application. Supply an idempotency key for runs and file operations. Map `list_files`, `read_file`, `view_image`, and `get_file` to the `list`, `read`, `view`, and `get` file operation kinds. Poll for operation completion. Decode `view_image` content, validate the supported raster image type, and pass the bytes as image input to the model. Use `get_file` only when delivering an artifact to the user, and use the returned storage reference in the trusted backend to serve it.

## Rendering and Office files

Use Pango with the bundled Noto fonts to render English, Bangla, Hindi, and Arabic to PDFs or images. To add text to video, render it with Pango and use the resulting image in FFmpeg. The sandbox image includes Python libraries for Office documents, PDFs, and images, and LibreOffice for headless conversion. For non-English Office content, set the language, paragraph direction, and font in the document, then preview it in the intended viewer. Layout and font rendering vary across viewers.
