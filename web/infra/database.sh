#!/usr/bin/env bash
# Linux host, from any working directory. Secrets come from the operator's environment.
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")/.."

fail() { echo "ERROR: $*" >&2; exit 1; }

case "${1:-}" in
    backup) [[ $# == 1 ]] || fail "backup takes no arguments" ;;
    restore-test)
        [[ $# -le 2 && ${2-latest} =~ ^(latest|[0-9a-f]{8,64})$ ]] || fail "Use latest or a snapshot ID"
        ;;
    *) fail "Usage: bash infra/database.sh backup | restore-test [snapshot-id]" ;;
esac

: "${RESTIC_REPOSITORY:?Set a dedicated restic repository}"
: "${RESTIC_PASSWORD_FILE:?Set an absolute path to a private restic password file}"
[[ $RESTIC_PASSWORD_FILE == /* && -s $RESTIC_PASSWORD_FILE ]] || fail "Missing password file"
command -v restic >/dev/null || fail "Install restic 0.18+"
tag=easyafk-postgres

if [[ $1 == backup ]]; then
    # Restic discards the snapshot if pg_dump or Compose exits unsuccessfully.
    exec restic backup --tag "$tag" --stdin-filename easyafk.dump --stdin-from-command -- \
        docker compose exec -T db pg_dump --no-password -U easyafk -d easyafk -Fc
fi

# No Compose, host mounts, network, or application processes in the drill.
# Use the ID returned by docker run for every operation, including cleanup.
name=easyafk-restore-$(cat /proc/sys/kernel/random/uuid)
id=
cleanup() {
    if [[ -n $id ]]; then
        docker rm -fv "$id" >/dev/null || fail "Remove the isolated container $name manually"
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP
echo "Starting disposable database $name"
id=$(docker run -d --name "$name" --network none \
    --tmpfs "/var/lib/postgresql/data:rw,nosuid,nodev,size=${RESTORE_TMPFS_SIZE:-1g}" \
    -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_DB=easyafk postgres:17-bookworm)

# The temporary initialization server only listens on a Unix socket.
for attempt in {1..60}; do
    if docker exec "$id" pg_isready -q -h 127.0.0.1 -U postgres -d easyafk; then break; fi
    [[ $attempt != 60 ]] || fail "Temporary PostgreSQL failed to start"
    sleep 1
done
docker exec "$id" psql -Xq -v ON_ERROR_STOP=1 -U postgres -d easyafk \
    -c 'CREATE ROLE easyafk LOGIN; GRANT USAGE, CREATE ON SCHEMA public TO easyafk;'

# Do not log failed COPY rows. Check both restic and pg_restore exit codes.
restic dump --tag "$tag" "${2:-latest}" /easyafk.dump |
    docker exec -i "$id" pg_restore --exit-on-error --single-transaction \
        --no-owner --no-acl -U easyafk -d easyafk 2>/dev/null ||
    fail "Restore failed. Check the snapshot, PostgreSQL version and tmpfs size."

docker exec -i "$id" psql -Xq -v ON_ERROR_STOP=1 -U easyafk -d easyafk <<'SQL'
DO $$
BEGIN
    IF (SELECT count(DISTINCT app) FROM django_migrations
        WHERE app IN ('accounts', 'billing', 'auth')) <> 3 THEN
        RAISE EXCEPTION 'Missing application migrations';
    END IF;
    PERFORM u.id, s.subscription_id, l.digest, d.token_digest
    FROM auth_user u LEFT JOIN billing_subscription s ON u.id = s.user_id
    LEFT JOIN accounts_license l ON u.id = l.user_id
    LEFT JOIN accounts_device d ON l.id = d.license_id LIMIT 1;
    PERFORM event_id FROM billing_webhookreceipt LIMIT 1;
END $$;
SQL
echo "Restore and application schema checks passed."
