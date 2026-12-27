# EasyAFK Pro for Windows

This is the storefront and subscription service for the Windows launcher in
[../windows](../windows/README.md). The installer contains the real local
[dashboard](../dashboard/index.html). The site manages subscriptions, keys,
installer downloads and activation slots. Game credentials stay on the PC.

## Try it locally

Use a full Git checkout, the .NET 8 SDK, Python 3.12+ and
[uv](https://docs.astral.sh/uv/). From the repository root on Windows,
build the local installer and start the test service.

```powershell
uv run --no-project --python 3.13 python scripts/package-pro.py --origin http://127.0.0.1:8000
Set-Location web
uv sync --locked --python 3.13
uv run python manage.py migrate
$env:EASYAFK_LOCAL_DEMO = '1'
uv run python manage.py runserver 127.0.0.1:8000
```

For a quick tour, go to [Sign in](http://127.0.0.1:8000/login/) and choose
**Open local demo account**, then go to step 3. Each new demo session gets
its own synthetic trial. This shortcut requires loopback, development mode,
SQLite and no SMTP or Stripe credentials. The production image excludes it.
Omit the environment variable to test only the regular email flow.

1. Open [the local storefront](http://127.0.0.1:8000/). Sign in with
   `demo@example.com`. In development without SMTP, Django prints the
   eight-digit code to the server terminal. Enter it in the same browser.
2. In another terminal in `web/` run
   `uv run python manage.py preview_plan demo@example.com`.
   This simulates a trial on a verified account. It is restricted to debug
   mode with SQLite and refuses to modify Stripe accounts.
3. Reload **My account** and choose **Download**. Download
   **EasyAFKSetup.exe** and use **Show key** to copy your activation key.
   The source ZIP accompanies this exact desktop build. The test EXE
   points to loopback and is unsigned. Never distribute the local build.
4. Run the installer only on a Windows test PC that meets the
   [requirements](../windows/README.md). It installs a dedicated Ubuntu
   environment in WSL 2, uses substantial disk space and may change WSL swap
   settings. Leave the launcher open and enter your key in the dashboard.
5. Review activated PCs in the account. Deactivate one or replace the key
   to revoke every activation. End the test with
   `uv run python manage.py preview_plan demo@example.com --end`.

### Local activation from Windows and WSL

The desktop verifies keys from Linux. With default WSL networking,
`127.0.0.1` inside WSL points to the Linux guest. To share one local URL,
build the local installer as above, stop any existing server on port 8000
and run this command from the repository root in Windows PowerShell.
It requires Docker Engine in the default WSL 2 distro and Windows
localhost forwarding.

```powershell
.\scripts\preview-web.ps1
```

The [preview script](../scripts/preview-web.ps1) builds the image, mounts
the local web directory and runs a development server on Linux loopback.
It reuses the local SQLite database and enables the demo account shortcut.
Visit [the storefront](http://localhost:8000/). Stop with Ctrl+C or run
`wsl.exe --exec docker stop easyafk-local-preview` from another terminal.
Keep only one development server running against the database. Use an
HTTPS staging origin reachable from both platforms for production testing.

## Explore the customer journey

Use the localized storefront paths `/en/` and `/th/` for English and Thai
campaigns. Opening either path selects that language for the rest of the
visit. In development and Stripe test mode the site asks search engines
to skip indexing.

Open a fresh local demo and choose **Billing**. Switch between a trial,
payment, scheduled cancellation, a failed payment and an ended plan.
Losing access removes this synthetic user's key, linked computers and
backup. Selecting **Payment received** after a failure issues a new key.
The simulator creates no charges, receipts or provider requests and is
excluded from the production image.

**Security** shows recent activity and offers account export, sign-out
of other browsers, removal of a cloud backup, and a deletion request
through support. For real accounts, viewing or rotating a key, opening
Stripe or invoices, exporting data and clearing a backup require a verified
sign-in within the last 15 minutes. Verification never replays an action.
Deleting an account requires review and does not cancel a Stripe subscription.

With the preview running and its Windows test release built, run this in
a second terminal from `web/`. It creates disposable demo users on loopback.

```sh
uv run --locked --with playwright python -B ../scripts/test-local-saas.py
```

## How the subscription works

- Sign-in codes are single-use, limited to five attempts and valid for ten
  minutes. Customer pages, Windows launcher controls, activation and the main
  dashboard support English and Thai. Some advanced settings, external
  program messages, diagnostic logs and the staff portal are in English.
  Both languages use the same USD price.
- Stripe Checkout collects a card and offers one trial per verified account.
  The initial defaults are seven days, then USD 9.99 monthly,
  with three activated PCs. An email address is the account identity. One
  person could create multiple accounts.
- A [signed Stripe event](https://docs.stripe.com/billing/subscriptions/webhooks)
  triggers a fresh lookup. The service verifies customer, selected price,
  trial or paid invoice period and expiry before enabling the download and
  key. A success URL alone cannot enable access. The worker sends links
  to the installer and account by email, without disclosing the key.
- Customers can change payment methods, review invoices and cancel through
  the Stripe portal. Scheduled cancellation preserves access until the
  confirmed end date. Uninstalling the program does not cancel billing.
- Activation exchanges the key, a random installation ID and an OS label
  for an opaque token. Django enforces the installation limit and retains
  token digests. The key is recoverable with a separate server secret.
  Activation does not upload Roblox usernames, cookies or game activity.
- The launcher verifies the token when it starts and every four minutes.
  An open dashboard can tolerate connectivity failures for up to 15 minutes
  from its last successful check, bounded by the confirmed expiration time.
  Server rejection ends access on receipt. Restarts require an online check.
  Users can still stop sessions and remove saved
  accounts after expiry. Removing an activation frees a slot. A compromised
  key should be replaced because it could be used to activate a PC again.
- The paid launcher has its own Windows shortcut and installed executable.
  Both editions use the existing WSL installation and saved accounts.
  Pro checks for [new releases](PRO-UPDATES.md) at most once a day.
  Subscribers choose when to download and run the new installer.
- Subscribers can explicitly [back up five display preferences](preferences/README.md)
  and restore or delete them. Account and game data stay on the PC.
- [Customer support](support/README.md) includes setup guides and private
  tickets under `/help/`. [Staff setup](operations/README.md) covers
  separate sign-in, permissions, activation review and the activity log.

## Production

Use the [launch checklist](GO-LIVE.md) and [deployment guide](DEPLOY.md) before collecting payments. Configure the
HTTPS domain, PostgreSQL, SMTP, Stripe, signed Windows release and worker.
Confirm the bilingual terms, privacy disclosures, refunds, taxes and support
address with a qualified reviewer. Test the full purchase and cancellation
cycle against Stripe's sandbox before enabling live billing.

The original code is distributed under the [GPL](../LICENSE). A recipient
can inspect and modify their local copy. Access to the hosted account and
official installer is enforced on the server. Never include backend code,
deployment secrets or customer records in a desktop package.

EasyAFK is unofficial. [Roblox's third-party program rules](https://en.help.roblox.com/hc/en-us/articles/56300668614548-Third-Party-Programs-and-Your-Roblox-Account)
prohibit multiple clients on one device and automated play. Existing launcher
capabilities raise compatibility and account risks. Review authorization and
product scope before offering it for sale.

## Tests

From `web/` run the following. The browser test expects Chrome. Tests
simulate Stripe HTTP responses and keep test mail in memory.

```sh
uv run --locked python manage.py test
uv run --locked --with playwright python manage.py test browser_smoke operations.browser_smoke preferences.browser_smoke support.browser_smoke
uv run --locked python manage.py makemigrations --check --dry-run
uv run --locked python -B ../scripts/test-license.py
uv run --locked python -B infra/test_ops.py
```

Use a dedicated PostgreSQL test URL in `DATABASE_URL` for the simultaneous
last-slot test. Linux runs extra tests of the original dashboard gates.
On Windows run `./windows/test-pro-build.ps1` from the repository root to
verify the service address and build flag across Pro and community builds.
