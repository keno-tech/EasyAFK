# EasyAFK Pro launch checklist

Use this list for a new market or release. Keep the staging database,
Stripe account mode, mail recipients, keys and installer origin separate
from production. Record the release version, test date and person responsible
for each sign-off in your private release record.

## Before taking payments

- [ ] Resolve the platform issue first. [Roblox's published rules](https://en.help.roblox.com/hc/en-us/articles/56300668614548-Third-Party-Programs-and-Your-Roblox-Account)
  prohibit automated play and multiple clients on one device. Obtain explicit
  authorization for affected features or remove them from the commercial build.
  Review [media rights](ARTWORK.md) and match each demo to the shipped product.
  The 50-profile example measures saved profiles. It makes no concurrency claim.
- [ ] Review the [desktop license](../LICENSE) and distribution obligations.
  Preserve the corresponding source, original notices and build instructions
  for every delivered version. Keep service credentials out of client builds.
- [ ] Confirm seller identity, support address, refund policy, retention,
  deletion workflow, customer eligibility and tax handling for each market
  with qualified reviewers. Check English and Thai terms and privacy text.
  Automatic tax collection is off. Deletion requests go to support.
- [ ] Confirm the offer in both languages. One verified account gets a
  seven-day card trial, then USD 9.99 monthly and up to three activated PCs.
  Follow [deployment](DEPLOY.md) for the matching Stripe price, portal
  configuration, webhook events and authenticated email sender.

## Prove the journey in staging

- [ ] Configure HTTPS, PostgreSQL and the worker. Build for the staging hostname,
  [sign and verify on Windows](PRO-UPDATES.md), transfer the installer and
  source, then publish the manifest last. Use the approved certificate pin.
- [ ] Follow the [operations guide](infra/README.md) with `--test-mode` on
  preflight and readiness. Use `--providers` to verify the Stripe price and SMTP
  login. These checks never exercise actual mail delivery or payment.
- [ ] With Stripe test keys and `CHECKOUT_PAUSED=0`, sign in through real test
  inboxes in both languages. Abandon Checkout once, then start a trial.
  Confirm a single subscription, instructions without a raw key, a working
  download and a scheduled 72-hour reminder. Repeat webhook delivery and
  check for duplicate grants or duplicate mail.
- [ ] On a clean Windows test machine, verify the signature, install, activate,
  restart, check the update notice, and remove the PC from the account.
  Check revocation at the next verification. Test the three-PC limit and
  replacing a compromised key. Keep game logins out of these tests.
- [ ] Exercise [billing recovery](billing/README.md) with a successful
  renewal, hosted invoice, failed payment, recovery, cancellation at renewal
  and expiry. Confirm a full refund revokes access. Cancel separately in Stripe
  when future charges must stop. Check recovery after a missed webhook.
- [ ] Create individual [operators](operations/README.md) and test a private
  [ticket](support/README.md), re-verification, account export and session
  revocation. Check a viewer cannot perform manager actions.
- [ ] Test alerts for a worker failure and an unavailable site. Run an
  encrypted backup and an isolated [restore drill](infra/README.md).
  Keep the previous signed release and matching secrets available for recovery.

## Open sales and handle incidents

1. Start production with `CHECKOUT_PAUSED=1` in `web/.env`, live provider
   settings and a signed release built for the public origin. Run preflight
   and readiness with `--providers` and omit `--test-mode`. Confirm the paused
   notice appears in English and Thai. Verify the support inbox and staff login.
2. When approved, set `CHECKOUT_PAUSED=0`. From `web/`, use the same Compose
   files as at startup and run `docker compose up -d --wait --wait-timeout 150`.
   Repeat `python3 infra/ops.py ready --providers`. Check both storefronts,
   then monitor the first authorized purchase, webhook, email and activation
   in the staff console.
3. To stop **new** checkout sessions, set the switch back to `1` and repeat
   the Compose command. Existing Stripe checkout links may still complete.
   Renewals continue. Portal access, cancellations, webhooks and licensed
   downloads remain available. Review pending sessions and billing separately
   in Stripe. Keep reconciliation running while you investigate.
