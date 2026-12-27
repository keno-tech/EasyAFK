# EasyAFK billing and payment recovery

The service sells one monthly card subscription at USD 9.99. Follow the
[deployment checklist](../DEPLOY.md) for the monthly price, trial settings, customer
portal, HTTPS origin, signed webhook and release files. Keep sandbox and live
customers in separate databases. Run migrations before starting either the web
container or the worker.

## Stripe setup

Use a **snapshot** webhook at `/billing/webhook/`. Preserve the raw body and
`Stripe-Signature` through the proxy. Subscribe to the events below.

```text
checkout.session.completed
checkout.session.expired
customer.subscription.created
customer.subscription.updated
customer.subscription.deleted
customer.subscription.paused
customer.subscription.resumed
invoice.paid
invoice.payment_failed
invoice.marked_uncollectible
invoice.voided
charge.refunded
refund.updated
refund.failed
charge.dispute.created
charge.dispute.updated
charge.dispute.closed
charge.dispute.funds_reinstated
charge.dispute.funds_withdrawn
```

The API key needs to create customers, create and expire Checkout sessions,
start portal sessions and read prices, sessions, subscriptions, invoices,
invoice lines, [invoice payments](https://docs.stripe.com/api/invoice-payment/list),
PaymentIntents, charges and [disputes](https://docs.stripe.com/api/disputes/list).
Verify restricted keys against the sandbox before launch. The service never
issues a refund, cancels a plan or submits dispute evidence automatically.

## When access changes

Both signed events and the scheduled worker retrieve current Stripe data under
the same per-account lock. The Checkout return URL cannot issue a key. A
duplicate event is safe to redeliver. If verification fails, its receipt rolls
back and Stripe can retry.

- An abandoned Checkout frees the pending slot without using the free trial.
  A confirmed trial ends at the earliest verified cutoff.
- A paid period requires a matching subscription item, price, paid invoice
  line and captured charge. Draft renewals cannot extend the previous period.
  This integration expects dedicated card payments. Offline payment records
  and payments split across invoices require manual review.
- The worker rechecks the **current invoice** on every refresh. Full refunds,
  unresolved disputes and lost disputes revoke the current key and devices even
  if the invoice still says paid. A partial refund retains access. A chargeback on an
  older invoice does not block a newer, separately paid period.
- When Stripe confirms a dispute win, failed refund or new qualifying payment,
  a revoked key is replaced. Customers receive instructions and must reactivate
  their PCs. A scheduled cancellation keeps access through its confirmed end.
- **Refunding does not stop future Stripe billing.** If a customer is leaving,
  also cancel the subscription in Stripe. Review disputes in Stripe and respond
  by the deadline. Resolve a disputed or refunded payment there before trying
  to restore access.

## Worker and backfill

Run this alongside `manage.py maintain` about once per minute. Run from
`web/` in the same environment as the service.

```sh
python manage.py reconcile_billing --limit 25 --budget 30
```

The first pass after migration starts with accounts that have never been
checked. Further passes continue the backfill. Pending Checkout is first due
after two minutes. Still-open sessions and pending payments retry after five
minutes. Active subscriptions are checked at least every six hours or when
access expires, whichever is earlier, subject to worker capacity. Webhooks
trigger immediate checks. The account query skips local previews, terminal
subscriptions and rows locked by another PostgreSQL transaction.

The budget in seconds is checked before starting each account. A request
already in flight may finish later. Successful accounts commit independently.
On a Stripe failure, existing access never extends. The next attempt is due
after 1, 2, 4, 8, 16, 32, then 60 minutes. A rate limit, authentication or
permission error stops that batch. A failed batch returns a nonzero exit
code and reports only internal subscription IDs, exception classes and retry
delays. Monitor the worker health check, failed webhook deliveries and
repeated batches hitting the limit. Increase capacity for sustained backlogs.

To force a single queued or ongoing account immediately, substitute the local
`billing.Subscription` UUID printed in the error log.

```sh
python manage.py reconcile_billing --subscription UUID
```

## Subscription emails

Migration `0004_lifecycle_email` enables a transactional mail queue. After
each confirmed Stripe refresh, the service schedules the most recent relevant
notice. No email is sent during webhook handling. Run `python manage.py maintain`
once per minute alongside reconciliation. Its call to
`billing.notices.deliver_due()` checks up to 25 queued notices and stops
starting new attempts after 20 seconds. An in-flight send may finish later.

Customers receive messages in their checkout language. Prices reflect the
original subscription, including existing THB plans. New plans are USD 9.99
per month. English dates use UTC and Thai dates use Bangkok time.

- A trial reminder is due 72 hours before confirmed expiry or immediately
  for a shorter trial. The Django setting `TRIAL_REMINDER_HOURS` overrides
  this lead time. A trial set to cancel does not receive a renewal reminder.
- A scheduled cancellation confirms the remaining access date. The final
  message waits for Stripe to confirm the subscription has ended.
- A first verified payment confirms paid access. A failed payment pauses
  access and prompts the customer to review billing. A successful recovery
  notifies them to use their current key. Routine renewals and draft invoices
  do not trigger these notices. Stripe still provides receipts and invoices.

Review any overlapping Stripe customer emails during setup. Keep required
transactional notices enabled. No additional Stripe webhook events are needed.
The delivery worker locks and rechecks the current subscription before each
send. A new checkout, changed status or changed period can invalidate an old
message. Synthetic trials never enqueue billing notices. Active accounts with a
failed or stale reconciliation wait for a successful refresh.

The queue stores notice type, subscription reference, scheduling and delivery
metadata. It stores no recipient email addresses, rendered messages, payment
credentials, keys or SMTP error text. Messages link directly to the account.
Transient SMTP failures retry after one minute, doubling up to one hour.
Trial reminders expire at the trial deadline. Other messages expire after
48 hours or at the end of the applicable access period, whichever is earlier.
The worker reports failed sends and prunes up to 250 completed or discarded
entries older than 35 days per pass. SMTP delivery is at least once during
retries. A crash after SMTP acceptance and before database commit can cause
a duplicate.

Use `uv run --locked python manage.py test billing` to exercise the offline
Stripe and email fixtures. Before enabling live payments, test both languages,
renewal, failed renewal, cancellation, replayed events, a missing webhook,
a partial and full refund and a dispute against a [Stripe sandbox](https://docs.stripe.com/billing/testing).
