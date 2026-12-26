#!/usr/bin/env bash
# Disposable Linux test host only. Format a new temporary file, never a host device.
set -Eeuo pipefail
: "${SANDBOX_IMAGE:?Set SANDBOX_IMAGE to a locally pulled or built candidate}"
temp=$(mktemp -d)
root="$temp/ssd"
db=""
cleanup() {
    if [[ -n "$db" ]]; then docker rm -f "$db" >/dev/null; fi
    if mountpoint -q "$root"; then sudo umount "$root"; fi
    rm -f -- "$temp/test.img"
    rmdir "$root" "$temp"
}
trap cleanup EXIT
mkdir "$root"
truncate -s 2G "$temp/test.img"
mkfs.ext4 -q -O quota,project -E quotatype=prjquota "$temp/test.img"
sudo mount -o loop,prjquota,nodev,nosuid,noexec "$temp/test.img" "$root"
cat /proc/sys/kernel/random/uuid | sudo tee "$root/host-id" >/dev/null
db=$(docker run -d --rm -p 127.0.0.1::5432 -e POSTGRES_PASSWORD=test-password \
    -e POSTGRES_DB=nivritcore_test postgres:17)
for attempt in {1..60}; do
    if docker exec "$db" pg_isready -h 127.0.0.1 -U postgres; then break; fi
    sleep 1
done
address=$(docker port "$db" 5432/tcp)
export DATABASE_URL="postgresql+asyncpg://postgres:test-password@$address/nivritcore_test"
export NIVRITCORE_TEST_DATABASE_URL="$DATABASE_URL"
docker run --rm --network host -e DATABASE_URL nivritcore-worker:test alembic upgrade head
docker run --rm --network host --cap-add SYS_ADMIN \
    -v /var/run/docker.sock:/var/run/docker.sock -v "$root:$root" -v "$PWD/tests:/tests:ro" \
    -e WORK_ROOT="$root" -e DATABASE_URL -e NIVRITCORE_TEST_DATABASE_URL -e SANDBOX_IMAGE \
    -e PYTHONPATH=/srv/nivritcore -e MAX_RUN_SECONDS=15 -e PER_WORKER_SLOTS=2 -e TOTAL_WORKER_SLOTS=2 \
    nivritcore-worker:test python /tests/sandbox_smoke.py
