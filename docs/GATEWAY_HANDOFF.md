# AI gateway coding agent prompt

Update the AI gateway’s NivritCore integration for v0.6.0. Work in the gateway repository. Inspect its coding instructions, authorization rules, conversation lifecycle, tool dispatcher, file delivery, retries and tests first. Implement the change using its existing conventions and verify it. Keep the gateway’s public chat API and existing chat history intact.

## Map each conversation to one session

- The gateway owns conversation creation. Use a stable `session_id` for each gateway conversation. Reuse it across messages, retries, reconnects and process restarts. A second conversation gets a fresh session ID.
- The gateway chooses `workspace_id` according to who may share files. Reuse the existing authorized ownership boundary. A personal workspace can serve multiple conversations for one user. Use a distinct workspace for each conversation that needs isolation. If the gateway has no established sharing policy, confirm it before enabling sharing.
- Every command can read and modify the entire workspace, including other session directories. Authorize the workspace and conversation on every request, including polling and downloads. Resolve both IDs in trusted backend code. Never let model arguments or unchecked client IDs choose a workspace.
- Reuse existing stable IDs where possible. Both IDs are case-sensitive and match `^[A-Za-z0-9_~-][A-Za-z0-9._~-]{0,254}$`. They are scoped by application token, and session IDs are scoped by workspace. NivritCore manages filesystem UUIDs internally.

## Replace the old client calls

Use the configured NivritCore origin and server-side `Authorization: Bearer <gateway token>` on every API call. Define `W` as `/api/v1/workspaces/{workspace_id}` and `S` as `W/sessions/{session_id}`. Remove the old NivritCore conversation creation step and any `user_id` or `conversation_id` sent to NivritCore. The first accepted run or file POST creates missing records. GET and DELETE never allocate them.

These requests start two conversations sharing files. Send a different `Idempotency-Key` for each and use `Content-Type: application/json`. Wait for the first to succeed before submitting the second.

```http
POST /api/v1/workspaces/w1/sessions/s1/runs

{"language":"python","code":"from pathlib import Path; Path('/workspace/shared/note.txt').write_text('hello')"}

POST /api/v1/workspaces/w1/sessions/s2/file-operations

{"kind":"read","scope":"workspace","path":"shared/note.txt"}
```

| Gateway action | NivritCore request |
| --- | --- |
| Execute code | `POST S/runs` with `language` (`python`, `node`, `shell`) and `code`. Send authorized `skill_name` and `skill_prefix` together or omit both. |
| File tools | `POST S/file-operations` with the tool arguments and the corresponding `kind`. Map `list_files`, `read_file`, `view_image`, `write_file`, `edit_file`, `remove_file`, `get_file` to `list`, `read`, `view`, `write`, `edit`, `remove`, `get` respectively. An upload import uses `kind: import`, destination `path` and an allowed HTTPS `url`. |
| Check status | `GET S/operations/{id}?wait=55` using the operation’s returned `id`. Set the HTTP timeout above the wait and respect the server’s configured wait limit. |
| Inspect metadata | `GET S/files`, `GET S/file?path=…`, `GET S`, `GET W`, `GET W/usage`. File paths are relative. Default scope is `session`. Use `scope=workspace` for workspace-relative paths. |
| Delete a conversation | `DELETE S` and revoke access to its exports immediately. A never-used conversation may have no remote session. Deleted session IDs stay retired while the workspace exists. |

Only call `DELETE W` for an explicitly authorized whole-workspace deletion. It revokes every session and removes shared data.

## Handle operations and files

1. Generate one stable `Idempotency-Key` per logical run or file operation. Reuse the same key, IDs and body on a submission retry. Store the returned operation ID with the tool call so reconnects can resume polling. Keep credentials on the configured NivritCore origin.
2. Check the response body’s `status` even on HTTP 200. Poll `queued` or `running` operations until `succeeded` or `failed`. Honor `Retry-After` for active operations and retryable 503 responses within the gateway’s retry budget. On a dropped poll, resume the same operation. Surface 409 key conflicts, validation failures and access errors. Never replay a failed or interrupted run automatically. Writes may persist after failure.
3. Use `GET /api/v1/tools` as the tool schema reference. Run results no longer include automatic file diffs. Use an explicit list to discover files. Decode `view` results from base64 for supported image inputs. Use `get` only for user delivery. Fetch the returned `result.file.bucket` and `result.file.key` through the trusted backend’s existing S3 client. Treat the key as opaque and respect export expiry.

## Verify and report

Add tests for a first file POST without a create call, a resumed conversation, two sessions sharing a workspace, isolated workspaces, rejected unauthorized access, a lost submission response, a disconnected poll, terminal failure, file delivery and single-session deletion that preserves its sibling. Exercise the example above against a v0.6.0 test service if available. Use the project’s Docker environment where available.

Report the ID mapping and authorization checks, changed files, test results and any unverified integration steps. Flag legacy conversations whose files need a migration decision. The fresh v0.6.0 database does not import historical files automatically. Keep existing data intact.
