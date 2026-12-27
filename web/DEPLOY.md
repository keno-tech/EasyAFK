# Deploy EasyAFK Pro

Follow the [launch checklist](GO-LIVE.md) for staging, release approval
and incident procedures. Set `CHECKOUT_PAUSED=1` to stop new Checkout
sessions while keeping renewals, existing sessions, downloads, webhooks
and cancellation available. Reapply Compose after changing the switch.

Use a Linux host with Docker Engine, Compose v2.23.1 or newer, and an existing
TLS proxy. The service runs independently of the desktop dashboard. From
`web/`, run the local suite with `uv run --locked python manage.py test`.
It defaults to SQLite and mocks Stripe. CI also runs it against PostgreSQL.

## Configure the host

1. On first install, run `install -m 600 web/production.env.example web/.env`
   from the repository root. Fill every blank. Compose reads this file directly.
   Keep it private and avoid printing the resolved Compose config.
2. Set `SITE_URL` to the public origin, e.g. `https://app.example.com`. Generate
   four independent values with `openssl rand -hex 32`, one each for
   `DJANGO_SECRET_KEY`, `LICENSE_SECRET`, `POSTGRES_PASSWORD` and `DB_PASSWORD`.
   Use hex for the app password because Compose embeds it in the database URL.
   Preserve the license secret to recover existing keys. If it changes by
   mistake, restore the previous secret before issuing more keys. Old key
   digests continue to activate. On permanent loss, customers can replace a
   key from their account. Replacing a key revokes all its desktop activations.
3. Supply authenticated STARTTLS SMTP credentials, a verified sender and a
   support address. Sign-in codes and activation instructions depend on SMTP.
4. Redirect HTTP to HTTPS at the proxy. Accept only the public hostname and
   forward all paths to `http://127.0.0.1:8000`. Preserve `Host`, `Authorization`,
   `Stripe-Signature` and the raw request body. Compose enables `TRUST_PROXY`,
   so **overwrite** incoming `X-Forwarded-Proto` with `https` and `X-Real-IP` with
   the verified client IP used for rate limits. Keep port 8000 private. Disable
   proxy caching of dynamic responses and avoid logging credentials or bodies.

## Stripe

Use an isolated test deployment and database before going live. Set
`STRIPE_SECRET_KEY` to the server-side API key. Configure the price ID,
portal and webhook in the same Stripe account and mode as the key.

- Enable cards for hosted subscription Checkout. Create one active, fixed,
  monthly licensed USD price of $9.99 (999 cents) for quantity one.
  Set `STRIPE_PRICE_USD` to its `price_...` ID. The server rejects
  mismatched amounts and currencies. Both checkout languages use USD.
  Existing subscriptions retain their original Stripe terms.
  The app requests a card and applies the first trial (default 7 days).
  Checkout saves the chosen price ID and amount for later renewals. If you
  tested with a database created before billing migration 0002, populate
  missing price IDs and unit amounts from the original purchases first.
- Enable the customer portal for payment methods, invoices and cancellation.
  Disable plan and quantity changes. Checkout and the portal return to `/account/`.
  EasyAFK emails trial reminders 72 hours before expiry. Avoid duplicate
  reminders in the Stripe dashboard. Leave required transactional mail enabled.
  Confirm whether you need
  tax collection before selling in each jurisdiction. Automatic tax is
  not enabled by this implementation.
- Register a snapshot webhook at `https://app.example.com/billing/webhook/`
  using your hostname, including the trailing slash. Set `STRIPE_WEBHOOK_SECRET`
  to that endpoint's `whsec_...`. Subscribe to all of these events.

  ```text
  checkout.session.completed
  checkout.session.expired
  charge.refunded
  refund.updated
  refund.failed
  charge.dispute.created
  charge.dispute.updated
  charge.dispute.closed
  charge.dispute.funds_reinstated
  charge.dispute.funds_withdrawn
  customer.subscription.created
  customer.subscription.updated
  customer.subscription.deleted
  customer.subscription.paused
  customer.subscription.resumed
  invoice.paid
  invoice.payment_failed
  invoice.marked_uncollectible
  invoice.voided
  ```

## Build and start

On Windows with Git, Python 3.12+ and the .NET 8 SDK, run the packaging
script from the root of a full clone. Supply the exact public `SITE_URL`.
The package uses the real Windows project and its embedded EasyAFK dashboard.
The build needs the pinned runtime revision in the local Git history.

```sh
python scripts/package-pro.py --origin https://app.example.com
```

Copy `EasyAFKSetup.exe`, `EasyAFK-Pro-Source.zip` and `release.json` to the
host's `web/downloads/`. Make the directory traversable and files readable by
UID 10001. Publish the manifest last. The service checks the origin and both
SHA-256 digests before Checkout and distribution. Files are mounted read-only
outside static assets. Only authenticated trial or paid accounts can download
them. Keep prior source packages available for recipients of older releases.

The generated EXE is unsigned. Use the Windows signing script and its
`-VerifyOnly` step before deploying. Set `CODE_SIGNING_THUMBPRINT` on the
host to the approved publisher's 40 hex characters from a trusted source.
The web service blocks checkout and downloads outside development if the
pin is missing or the published signing record does not match. This also
applies to staging. Windows performs the signature and timestamp checks.
The manifest is a consistency check, separate from code signing. Pro releases
use manual updates via the account page to avoid installing a community build.
Follow the [Windows signing and update guide](PRO-UPDATES.md) and test the
signed release on a clean Windows PC. Rebuild for each origin and release.
Review [the storefront media](ARTWORK.md) and confirm permission to use
game captures, branding and advertised features before publishing.

```sh
cd web
docker compose config --quiet
docker compose build web
docker compose up -d --wait --wait-timeout 150
docker compose exec web python manage.py check --deploy
curl -fsS https://app.example.com/health/
```

The web container checks production settings, collects static files and applies
migrations before starting Gunicorn. Keep one web container and one worker.
Review deployment warnings. W005 and W021 reflect host-only HSTS without preload.
Expect HTTP 200 and `{"ok": true}` on **GET** `/health/` when PostgreSQL responds.
Check `/download/`, email sign-in, test Checkout and portal cancellation.
Confirm signed webhook deliveries return 200 and access follows Stripe state.
A browser return alone grants no access.

## Operations and recovery

- Follow the [infrastructure guide](infra/README.md) for optional Caddy TLS,
  readiness probes, alerts, encrypted backups and an isolated restore drill.
  Set up individual [staff accounts](operations/README.md) and test the
  [customer support queue](support/README.md) before inviting subscribers.
- Check `docker compose ps` and `docker compose logs --tail 100 web worker db`.
  The worker runs `python manage.py maintain` immediately and sleeps 60 seconds
  between runs. It emails download and activation instructions once a
  key is available and removes expired records. Activation emails retry
  after one minute, doubling the delay up to an hour. Check failed attempts
  and the next retry time on the customer's staff page. Investigate worker health,
  SMTP errors and failed Stripe deliveries. The worker also runs
  `reconcile_billing --limit 25 --budget 30` on each cycle to catch missed
  events. See [billing recovery](billing/README.md). Cancel in Stripe to
  stop future charges when issuing a refund. Never email raw keys.
- Back up before upgrades and on a schedule. From `web/`, write to a private
  path outside the checkout and copy encrypted backups off-host. Retain the
  matching secrets separately. The `pgdata` volume survives container
  replacement. Avoid `docker compose down -v`.

  ```sh
  (umask 077 && docker compose exec -T db pg_dump -U easyafk -d easyafk -Fc > "$HOME/easyafk-$(date +%Y%m%d-%H%M%S).dump")
  ```

- Test restores on an isolated host with a fresh volume and matching secrets.
  Run `docker compose up -d --wait db` first. Restore into the empty database
  before starting web and worker.

  ```sh
  docker compose exec -T db pg_restore --exit-on-error --no-owner --no-acl -U easyafk -d easyafk < backup.dump
  ```

- For upgrades, rebuild the packages and image, stop the old worker and web
  during the migration window, then repeat the startup and health checks.
  Database passwords are set on first initialization. Rotate the corresponding
  PostgreSQL roles as well as updating `.env` if either password changes.
