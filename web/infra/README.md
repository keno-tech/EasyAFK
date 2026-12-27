# EasyAFK production operations

Run from `web/` on Linux with Python 3.10+, Docker Engine and Compose
v2.24.4+ for the overlay. Follow [DEPLOY.md](../DEPLOY.md) for credentials,
Stripe events, packages, and upgrade order. Keep the same Compose project,
files and environment for **every** command, including scheduled jobs.
Do not use public CI logs for rendered Compose config or secrets.
Run `python3 -B infra/test_ops.py` for the offline monitor and preflight tests.

## Choose one ingress

Keep the base configuration for an existing TLS proxy. To use Caddy instead,
point the hostname's DNS at this host, check any AAAA record, free TCP 80/443
and allow inbound traffic on both. UDP 443 enables HTTP/3. Set `SITE_URL` to a
lowercase HTTPS DNS origin, with no trailing slash, path or port. From `web/`

```sh
export COMPOSE_FILE=compose.yaml:compose.edge.yaml
docker compose config --quiet
docker compose pull caddy
docker compose run --rm --no-deps -T caddy caddy validate --config /etc/caddy/Caddyfile
```

The overlay [clears the published web port](https://docs.docker.com/reference/compose-file/merge/#reset-value).
Caddy is the first Internet hop. It proxies the entire request to web over a
separate network, replaces X-Real-IP with the socket peer and uses Caddy's
[default forwarding rules](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy#defaults)
for X-Forwarded-Proto, -For and -Host. Leave CDN proxying off. An upstream
load balancer needs a separate trusted CIDR and client IP configuration.
Do not attach untrusted containers to either network. Keep Caddy's data volume
private and persistent for automatic certificate issuance and renewal.
Recreate Caddy after changing its bind-mounted file. Avoid `down -v`.

## Launch and gate

```sh
docker compose build web
python3 infra/ops.py preflight
docker compose up -d --wait --wait-timeout 150
python3 infra/ops.py ready --providers
```

For isolated staging append `--test-mode` to **each** Python command to
require test Stripe keys. The default expects live keys. Use four independent
32-byte hex secrets per DEPLOY.md and owner-only permissions on `.env`.

- Preflight renders Compose privately, checks settings, and runs a one-off
  web container without dependencies or migrations. It checks Django deployment
  warnings except the two documented HSTS warnings, email syntax, non-root
  execution, the approved publisher thumbprint, and the read-only private
  package files, origin and hashes. First run the independent Windows
  verification step in [the release guide](../PRO-UPDATES.md).
- Web startup runs migrations. Readiness checks service health, the running
  web image, migration history and pending migrations, collected static files,
  verified public HTTPS JSON health and anonymous redirects for both downloads.
  Run again after changes. Resolve failures before opening sales.
- Optional `--providers` on preflight or ready authenticates SMTP over STARTTLS
  and verifies the USD 9.99 Stripe price using Checkout's monthly-plan checks.
  This contacts the configured providers without sending email or creating
  billing objects. Test delivery, webhook signing, portal, licensed access and
  installer signatures separately as described in DEPLOY.md.

## Monitor and alert

Schedule this every minute, with an absolute path to your existing notifier.
Omit the hook if your scheduler already alerts on nonzero exit.

```sh
python3 infra/ops.py health --alert-hook /usr/local/sbin/easyafk-alert
```

Health checks configuration, one healthy database, web and worker (including
maintenance heartbeat), running Caddy when selected, and public GET
`/health/` with certificate verification and no redirects. Failure exits 1
and prints a safe diagnostic. The optional executable gets two arguments,
the action and diagnostic. It has ten seconds and inherits the operator
environment. Use a trusted owner-only file and deduplicate repeated failures
in the notifier. Test locally using `/bin/true` and an intentionally wrong
Stripe mode. Check `docker compose ps`, health status and restricted service
logs. Use an independent external uptime check for host or scheduler outages.

## Encrypted PostgreSQL backups

Install [restic 0.18+](https://restic.readthedocs.io/en/stable/040_backup.html#reading-data-from-a-command)
on the host. Use one private repository per deployment, preferably off-host.
For SFTP provision a restricted SSH identity and verify the server host key
before scheduling. Set the variables in a protected scheduler environment,
outside the repository and the web containers. Example for a new repository

```sh
export RESTIC_REPOSITORY=sftp:backup@backup-host:/backups/easyafk-production
export RESTIC_PASSWORD_FILE=/etc/easyafk/restic-password
# Provision a unique random password file (0600) and escrow a separate copy first.
restic init
bash infra/database.sh backup
restic snapshots --tag easyafk-postgres
bash infra/database.sh restore-test
```

Run `init` once. Back up daily and before upgrades. The backup streams a
custom-format dump from the Compose database through restic's
`--stdin-from-command`. No plaintext dump file is written. A failed command
aborts snapshot creation. Keep separate secure copies of the repository
password, matching environment (especially LICENSE_SECRET), application
revision, signed installer, source archive and manifest. Restrict deletion
on the backup destination and keep an independent immutable copy.

Use a scheduler with failure notifications and overlap protection, e.g.
`flock -n /run/lock/easyafk-backup bash infra/database.sh backup` under a
user with access to that lock directory. Alert on a missing daily snapshot.
Run the restore test weekly and `restic check --read-data` periodically.
Review retention using `restic forget --tag easyafk-postgres --keep-daily 14 --keep-weekly 8 --keep-monthly 12 --dry-run`
before applying a policy with a separate maintenance identity.

## Restore drill and incident recovery

`bash infra/database.sh restore-test [snapshot-id]` defaults to the latest
tagged backup. Supply a trusted snapshot from this repository only. It
creates a unique PostgreSQL 17 container without networking or host mounts,
restores as the unprivileged app role in a single transaction, checks migration
records and core tables, and removes the container on exit. It never starts
web or worker. Allow room for the uncompressed database, indexes and WAL.
Set e.g. `RESTORE_TMPFS_SIZE=4g` if needed. Use a trusted host with encrypted
or disabled swap. After power loss or a forced kill, inspect the printed
container name and remove only that drill container if still present.

For actual recovery use a fresh isolated host and empty project volume.
Verify the chosen snapshot with the drill first. Recover the matching secrets
and artifacts, block outbound mail and billing traffic, and start only the DB
using the matching Compose configuration. From a Bash shell on that host

```sh
set -euo pipefail
docker compose up -d --wait db
restic dump "${SNAPSHOT_ID:?Select a verified snapshot ID}" /easyafk.dump |
  docker compose exec -T db pg_restore --exit-on-error --single-transaction \
    --no-owner --no-acl -U easyafk -d easyafk
```

Keep the previous installation intact and offline. Check restored records
privately, preflight the matching image, coordinate DNS and ingress cutover,
and ensure only one worker can send mail. Repeat readiness and reconcile
missed Stripe deliveries before reopening sales.
