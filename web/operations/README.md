# EasyAFK staff console

Open `/ops/login/` in a dedicated browser profile. The console is in English.
The password check sends an eight-digit code to the operator’s own mailbox.
The latest code works only in the requesting session. It expires after
five minutes or five incorrect attempts. Completing both checks starts
a 30-minute staff session and replaces any customer login in that browser.
Public email sign-in alone never opens staff views.

## Provision an operator

Run these commands from `web/` on a trusted machine. Replace the example name
and address with a unique staff username and a dedicated mailbox. Protect
that mailbox with MFA. The command prompts for a password without echoing it.
It refuses to promote an existing customer or overwrite a staff account.

```sh
docker compose exec web python manage.py migrate
docker compose exec web python manage.py create_operator ellis ellis@example.com --role manager
```

For local development run `uv run --locked python manage.py` with the same
arguments. The development mail backend prints codes to the server terminal
when SMTP is absent. Keep that output private. Production requires verified
SMTP, HTTPS, a trusted proxy configured to overwrite client IP headers and
the regular background worker. See [deployment](../DEPLOY.md).

| Role | Access |
| --- | --- |
| `viewer` (default) | Search customers and inspect billing and device status |
| `support` | Viewer access, ticket queue, resend activation instructions, remove individual PCs |
| `manager` | Support access, replace keys and view the staff activity log |

To revoke an operator’s access, run
`docker compose exec web python manage.py disable_operator ellis`.
This disables the account, invalidates the password and cancels outstanding
staff codes. Existing sessions fail on the next request. It preserves the
activity log and rejects customer and superuser accounts.

## Support workflow

- Search by email fragment, exact numeric user ID or exact Stripe customer
  or subscription ID. Search values travel in the POST body. Avoid recording
  request bodies in logs. Click a total to open its customer list. Search
  within that list using the filter selector. Dashboard totals always
  cover the full customer base, independently of search.
- Verify the request and customer identity before any changes. Each action
  has a five-minute review form. Choose a reason, confirm ownership, then
  check **Activity** for the result. The activity log stores staff references,
  customer and PC IDs, actions, times and preset reasons. Set an appropriate
  access and retention policy for the database and backups.
- **Remove PC** frees one slot. An exposed key can still reactivate it. Use
  **Replace key** after a verified compromise to unlink every PC and queue
  instructions. **Resend instructions** uses the same worker. Keys stay in
  the customer portal. Staff never need to request them.
- **Activation review** shows accounts with at least twice the plan's PC
  allowance in new links or four full-slot attempts today (UTC). This filter
  never suspends a subscription. Check with the customer before taking action.
  The maintenance worker retains up to 14 days of these daily counts.
- Handle refunds, cancellation and other billing changes in Stripe. They
  propagate via the billing service. Monthly totals use stored prices for
  paid plans set to renew. Historic THB plans remain separate from USD.
  These sums exclude trials, local previews, scheduled cancellations
  and fees. They describe current plans and do not measure cash collected.
  **Paid** and **On trial** include accounts with access remaining until
  cancellation. **Canceled** counts current canceled records, so a
  resubscription changes this number.

## Reading launch checks

- **Trial setup** counts current trial subscriptions once per account,
  even when several PCs are linked. A trial without a linked PC might have
  had one in the past. The next 48 hours include scheduled cancellations.
- **Past due or unpaid** matches those two billing states. Check the
  customer’s invoices in Stripe before planning a retry. The broader
  **All payment issues** filter includes pending payments and disputes.
- **Missing license** flags paid and trial plans with time left and no
  license record. **Instructions queued** matches active users with a
  current plan and an unsent license notice. A sent timestamp does not
  confirm inbox delivery.
- **Sync failures** shows accounts with a nonzero retry count.
  **Over 10 minutes late** counts eligible Stripe checks whose scheduled
  deadline passed more than ten minutes ago. Inspect the customer’s local
  reference, sync time and next deadline before troubleshooting.
- **Deployment checks** verifies local release files and checks whether
  Stripe credentials and the USD price are configured. It never calls
  external services. Webhook counts use unique retained receipt records.
  The latest sync may come from a webhook or a background check. Use worker
  logs for process health. Billing email due now and pending retries can
  overlap. Neither includes notices the worker has finished processing.

## Verification

```sh
uv run --locked python manage.py test operations
uv run --locked --with playwright python manage.py test operations.browser_smoke
```

The second command needs Chrome. Both suites create their own test data.
