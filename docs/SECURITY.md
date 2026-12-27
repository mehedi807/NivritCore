# Security

Use **Report a vulnerability** under the repository’s **Security** tab for private reports. Include the affected version and steps to confirm the issue without including secrets or user files. Enable private vulnerability reporting before publishing the repository.

Each gateway token identifies a calling application. The API scopes every workspace to its application and every session to its workspace. Only share a workspace among principals trusted to read and modify all its files. The gateway must authorize both IDs before calling the API. Use a TLS proxy for API traffic.

Keep the storage bucket private. Direct file delivery uses the trusted AI backend's credentials for the shared storage bucket. These credentials permit access across the bucket, so grant them only to applications trusted with every file in that bucket. The backend authorizes and serves files to its users.

The worker uses the Docker socket to start a warm gVisor container per active workspace and temporary containers for overlapping commands. Containers have a read-only root filesystem, networking disabled, and limits on CPU, memory, writable space, process count, and captured output. The container supervisor starts the program under an unprivileged UID and terminates its child processes after each run. A sandbox can access the entire assigned workspace, including other sessions. The worker controls the separate input and output mounts. It uses descriptor-relative operations and refuses symlinks when accessing user files. Store credentials in the API and worker configuration, outside those mounts.

Workers are trusted components: they hold the Docker socket and must run only on operator-controlled hosts.

The worker accepts import URLs from exact hostnames in `TRANSFER_HOSTS`. It resolves the hostname, connects to a public IP address from that DNS response, and verifies TLS against the hostname in the URL. Redirects are rejected.

Worker logs include the operation ID, status, elapsed time, and memory usage when available. Configure the proxy and logging pipeline to exclude credentials, request and response bodies, and file contents. Use an unversioned bucket so deleting a session removes its objects.

Only the trusted worker receives the Docker socket and `CAP_SYS_ADMIN` for project quotas. Treat worker access as host administration. Use dedicated hosts and restrict access to the worker root, identity file and backups. The gateway authenticates the user and authorizes every workspace, session and export. Application tokens grant access across that application's users.
