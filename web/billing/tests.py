"""Exercise Django + Stripe's real request encoder and signature verifier offline."""

import hmac
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from io import StringIO
from smtplib import SMTPException
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import stripe
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import CommandError, call_command
from django.db import connections, transaction
from django.test import Client, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from accounts import licenses
from accounts.models import Device, License

from . import notices, services
from .models import BillingNotice, Subscription, WebhookReceipt


def price(currency="usd"):
    return {
        "id": f"price_{currency}", "object": "price", "currency": currency, "active": True,
        "unit_amount": 999,
        "recurring": {"interval": "month", "interval_count": 1, "usage_type": "licensed"},
    }


def invoice_line(end, *, item="si_1", price_id="price_usd", proration=False):
    return {
        "id": "il_1", "object": "line_item", "period": {"end": end},
        "parent": {
            "type": "subscription_item_details",
            "subscription_item_details": {"subscription_item": item, "proration": proration},
        },
        "pricing": {"type": "price_details", "price_details": {"price": price_id}},
    }


def response(data):
    return json.dumps(data).encode(), 200, {}


@override_settings(
    SITE_URL="https://app.example.com",
    STRIPE_SECRET_KEY="sk_test_local",
    STRIPE_WEBHOOK_SECRET="whsec_local",
    STRIPE_PRICE_USD="price_usd",
    TRIAL_DAYS=7,
)
class BillingTests(TestCase):
    def setUp(self):
        self.enterContext(patch("billing.views.release_ready", return_value=True))
        self.user = get_user_model().objects.create_user(username="buyer", email="buyer@example.org")
        self.client.force_login(self.user)
        self.row = Subscription.objects.create(
            user=self.user, customer_id="cus_1", currency="usd", checkout_id="cs_1",
            price_id="price_usd", unit_amount=999,
        )
        self.end = int(time.time()) + 86400
        self.sub = {
            "object": "subscription", "id": "sub_1", "customer": "cus_1",
            "metadata": {"account": str(self.row.pk)},
            "collection_method": "charge_automatically",
            "status": "active", "currency": "usd",
            "latest_invoice": {
                "object": "invoice", "id": "in_1", "status": "paid", "amount_paid": 999,
                "currency": "usd", "customer": "cus_1",
                "lines": {"data": [invoice_line(self.end)]},
            },
            "items": {"data": [{"id": "si_1", "quantity": 1, "current_period_end": self.end, "price": price()}]},
        }
        self.session = {
            "object": "checkout.session", "id": "cs_1", "mode": "subscription", "status": "complete",
            "customer": "cus_1", "currency": "usd", "client_reference_id": str(self.row.pk),
            "subscription": self.sub,
        }
        self.charge = {
            "object": "charge", "id": "ch_1", "customer": "cus_1", "currency": "usd",
            "paid": True, "captured": True, "amount_captured": 999,
            "amount_refunded": 0, "refunded": False, "disputed": False,
        }
        self.payment = {
            "object": "invoice_payment", "id": "inpay_1", "invoice": "in_1", "status": "paid",
            "amount_paid": 999, "currency": "usd",
            "payment": {
                "type": "payment_intent",
                "payment_intent": {"object": "payment_intent", "id": "pi_1", "latest_charge": self.charge},
            },
        }
        self.http = Mock()
        self.payments = Mock(side_effect=lambda *_: response({
            "object": "list", "data": [self.payment], "has_more": False,
        }))
        self.disputes = Mock()

        def route(*args, **kwargs):
            path = urlsplit(args[1]).path
            if path == "/v1/invoice_payments":
                return self.payments(*args)
            if path == "/v1/disputes":
                return self.disputes(*args)
            return self.http(*args, **kwargs)

        self.enterContext(patch.object(stripe.RequestsClient, "request", side_effect=route))
        self.issue = self.enterContext(patch("billing.services.licenses.ensure_license", wraps=licenses.ensure_license))
        self.revoke = self.enterContext(patch("billing.services.licenses.revoke_license", wraps=licenses.revoke_license))

    def notify(self, event_id="evt_1", kind="checkout.session.completed", *,
               customer="cus_1", secret=None, live=False, age=0, payload=None):
        body = json.dumps({
            "object": "event", "id": event_id, "type": kind, "livemode": live,
            "data": {"object": payload if payload is not None else {"customer": customer}},
        })
        ts = int(time.time()) - age
        key = secret or settings.STRIPE_WEBHOOK_SECRET
        digest = hmac.digest(key.encode(), f"{ts}.{body}".encode(), "sha256").hex()
        return self.client.post(
            reverse("webhook"), body, content_type="application/json",
            HTTP_STRIPE_SIGNATURE=f"t={ts},v1={digest}",
        ).status_code

    def test_billing_forms_require_login_csrf_and_post(self):
        anonymous = Client()
        protected = Client(enforce_csrf_checks=True)
        protected.force_login(self.user)
        for name in ("checkout", "portal"):
            self.assertEqual(anonymous.post(reverse(name)).status_code, 302)
            self.assertEqual(protected.post(reverse(name)).status_code, 403)
            self.assertEqual(self.client.get(reverse(name)).status_code, 405)
        for unsupported in ("eur", "thb"):
            self.assertEqual(self.client.post(reverse("checkout"), {"currency": unsupported}).status_code, 400)
        with self.assertRaises(services.BillingUnavailable):
            services.checkout_url(self.user, "thb", "th")
        self.http.assert_not_called()

    @override_settings(CHECKOUT_PAUSED=True)
    def test_pausing_sales_keeps_existing_checkouts_and_portal_working(self):
        public = Client()
        self.assertNotContains(public.get("/en/"), "Start 7-day free trial")
        self.assertContains(public.get("/th/"), "ปิดรับสมาชิกใหม่ชั่วคราว")
        self.assertRedirects(self.client.post(reverse("checkout")), "/account/")
        page = self.client.get("/account/")
        self.assertContains(page, "New subscriptions are temporarily paused")
        self.assertNotContains(page, 'action="/billing/checkout/"')
        with self.assertRaises(services.BillingUnavailable):
            services.checkout_url(self.user, "usd", "en")
        self.http.assert_not_called()
        self.http.return_value = response(self.session)
        self.assertEqual(self.notify(), 200)
        self.assertIsNotNone(services.entitlement(self.user))
        self.assertNotContains(self.client.get("/account/"), "New subscriptions are temporarily paused")
        self.http.return_value = response({"object": "billing_portal.session", "url": "https://billing.stripe.com/1"})
        self.assertEqual(self.client.post(reverse("portal")).url, "https://billing.stripe.com/1")

    def test_new_thai_checkout_uses_verified_email_fixed_offer_and_card(self):
        self.row.delete()
        self.http.side_effect = [
            response(price()),
            response({"object": "customer", "id": "cus_new"}),
            response({"object": "checkout.session", "id": "cs_new", "url": "https://checkout.stripe.com/1"}),
        ]
        result = self.client.post(
            reverse("checkout"),
            {"currency": "usd", "customer": "cus_other", "price": "price_fake", "trial_days": 365},
            HTTP_ACCEPT_LANGUAGE="th",
        )
        self.assertEqual(result.url, "https://checkout.stripe.com/1")
        _, customer, session = self.http.call_args_list
        self.assertEqual(parse_qs(customer.args[3])["email"], [self.user.email])
        self.assertIn("Idempotency-Key", session.args[2])
        fields = parse_qs(session.args[3])
        self.assertEqual(fields["customer"], ["cus_new"])
        self.assertEqual(fields["locale"], ["th"])
        self.assertEqual(fields["line_items[0][price]"], ["price_usd"])
        self.assertEqual(fields["payment_method_types[0]"], ["card"])
        self.assertEqual(fields["payment_method_collection"], ["always"])
        self.assertEqual(fields["subscription_data[trial_period_days]"], ["7"])
        self.assertEqual(fields["subscription_data[metadata][trial_days]"], ["7"])
        self.assertEqual(fields["success_url"], ["https://app.example.com/account/?checkout=success"])
        row = services.subscription_for(self.user)
        self.assertEqual((row.price_id, row.unit_amount, row.checkout_locale), ("price_usd", 999, "th"))
        self.assertIsNone(services.entitlement(self.user))
        self.issue.assert_not_called()

    def test_reuse_open_session_or_expire_before_switching_language(self):
        self.session.update(
            status="open", metadata={"offer": "price_usd-7-en"}, url="https://checkout.stripe.com/1"
        )
        self.http.side_effect = [
            response(price()), response(self.session),
            response(price()), response(self.session), response({"status": "expired"}),
            response({"object": "checkout.session", "id": "cs_2", "url": "https://checkout.stripe.com/2"}),
        ]
        self.assertEqual(services.checkout_url(self.user, "usd", "en"), self.session["url"])
        self.assertEqual(services.checkout_url(self.user, "usd", "th"), "https://checkout.stripe.com/2")
        self.assertTrue(self.http.call_args_list[4].args[1].endswith("/cs_1/expire"))
        self.row.refresh_from_db()
        self.assertEqual(self.row.checkout_id, "cs_2")
        self.assertEqual(self.row.currency, "usd")
        self.assertEqual(self.row.price_id, "price_usd")
        self.assertEqual(self.row.unit_amount, 999)
        self.assertEqual(self.row.checkout_locale, "th")

    @override_settings(STRIPE_PRICE_USD="price_new", PRICE_USD_CENTS=1290)
    def test_replace_pending_offer_when_same_currency_price_changes(self):
        self.session.update(status="open", metadata={"offer": "price_usd-7-en"})
        self.http.side_effect = [
            response({**price(), "id": "price_new", "unit_amount": 1290}),
            response(self.session), response({"status": "expired"}),
            response({"object": "checkout.session", "id": "cs_2", "url": "https://checkout.stripe.com/2"}),
        ]
        services.checkout_url(self.user, "usd", "en")
        self.assertTrue(self.http.call_args_list[2].args[1].endswith("/cs_1/expire"))
        self.row.refresh_from_db()
        self.assertEqual((self.row.checkout_id, self.row.price_id, self.row.unit_amount), ("cs_2", "price_new", 1290))

    def test_retry_after_lost_checkout_response_reuses_idempotency_key(self):
        self.row.checkout_id = ""
        self.row.save()
        self.http.side_effect = [
            response(price()), stripe.APIConnectionError("No response"),
            response(price()),
            response({"object": "checkout.session", "id": "cs_2", "url": "https://checkout.stripe.com/2"}),
        ]
        with self.assertRaises(stripe.APIConnectionError):
            services.checkout_url(self.user, "usd", "en")
        services.checkout_url(self.user, "usd", "en")
        first = self.http.call_args_list[1].args[2]["Idempotency-Key"]
        self.assertEqual(self.http.call_args_list[3].args[2]["Idempotency-Key"], first)
        self.row.refresh_from_db()
        self.assertEqual(self.row.checkout_count, 1)

    def test_block_duplicate_checkout_during_webhook_delay_and_after_grant(self):
        self.http.side_effect = [response(price()), response(self.session), response(self.session), response(price())]
        with self.assertRaises(services.AlreadySubscribed):
            services.checkout_url(self.user, "usd", "en")
        self.assertEqual(self.notify(), 200)
        with self.assertRaises(services.AlreadySubscribed):
            services.checkout_url(self.user, "usd", "en")

    def test_portal_cannot_choose_another_customer(self):
        self.http.return_value = response({"object": "billing_portal.session", "url": "https://billing.stripe.com/1"})
        result = self.client.post(reverse("portal"), {"customer": "cus_other"}, HTTP_ACCEPT_LANGUAGE="th")
        self.assertEqual(result.url, "https://billing.stripe.com/1")
        fields = parse_qs(self.http.call_args.args[3])
        self.assertEqual(fields["customer"], ["cus_1"])
        self.assertEqual(fields["locale"], ["th"])
        self.assertEqual(fields["return_url"], ["https://app.example.com/account/"])

    def test_price_configuration_checked_before_checkout(self):
        self.http.return_value = response({**price(), "unit_amount": 1})
        with self.assertRaises(services.BillingUnavailable):
            services.checkout_url(self.user, "usd", "en")
        self.assertEqual(self.http.call_count, 1)

    def test_bad_signature_stale_live_or_unknown_webhook_cannot_grant(self):
        self.assertEqual(self.notify(secret="different"), 400)
        self.assertEqual(self.notify(age=600), 400)
        self.assertEqual(self.notify(live=True), 400)
        self.assertEqual(self.notify(customer="cus_unknown"), 200)
        self.assertEqual(self.notify(kind="unrelated.event"), 200)
        self.assertEqual(self.client.post(reverse("webhook"), b"{}", content_type="application/json").status_code, 400)
        self.http.assert_not_called()
        self.issue.assert_not_called()

    def test_paid_duplicate_and_out_of_order_cancellation(self):
        self.http.return_value = response(self.session)
        self.assertEqual(self.notify(), 200)
        self.assertEqual(self.notify(), 200)
        self.assertEqual(services.entitlement(self.user).expires_at, datetime.fromtimestamp(self.end, UTC))
        self.issue.assert_called_once_with(self.user)
        self.http.assert_called_once()
        desktop = Client()
        key = licenses.display_key(License.objects.get(user=self.user))
        activated = desktop.post("/api/v1/activate/", {
            "key": key, "name": "Home", "device_id": str(uuid4()),
        }, content_type="application/json")
        auth = {"HTTP_AUTHORIZATION": "Bearer " + activated.json()["token"]}
        self.assertEqual(desktop.post("/api/v1/verify/", **auth).status_code, 200)
        self.sub["status"] = "canceled"
        self.http.return_value = response(self.sub)
        self.assertEqual(self.notify("evt_2", "customer.subscription.deleted"), 200)
        self.revoke.assert_called_once_with(self.user)
        self.assertFalse(Device.objects.exists())
        self.assertFalse(License.objects.exists())
        self.assertEqual(desktop.post("/api/v1/verify/", **auth).status_code, 401)
        self.assertEqual(self.notify("evt_stale", "invoice.paid"), 200)
        self.assertEqual(urlsplit(self.http.call_args.args[1]).path, "/v1/subscriptions/sub_1")
        self.assertIsNone(services.entitlement(self.user))
        self.issue.assert_called_once()

    def test_price_change_does_not_break_pending_payment_or_renewal(self):
        self.http.return_value = response(self.session)
        with self.settings(STRIPE_PRICE_USD="price_new", PRICE_USD_CENTS=1290):
            self.assertEqual(self.notify(), 200)
            active = services.entitlement(self.user)
            self.assertEqual((active.price_id, active.unit_amount), ("price_usd", 999))
            license = License.objects.get(user=self.user)
            device = Device.objects.create(license=license, identity="test", name="Home", token_digest="token")
            self.sub["items"]["data"][0]["price"]["active"] = False
            self.http.return_value = response(self.sub)
            self.assertEqual(self.notify("evt_renewal", "invoice.paid"), 200)
            self.assertIsNotNone(services.entitlement(self.user))
            self.assertTrue(Device.objects.filter(pk=device.pk).exists())
            self.revoke.assert_not_called()

    def test_match_period_by_subscription_item_and_price_not_order(self):
        self.sub["latest_invoice"]["lines"]["data"] = [
            {"parent": {"type": "invoice_item_details"}, "period": {"end": self.end - 800}},
            invoice_line(self.end - 600, item="si_other"),
            invoice_line(self.end - 500, price_id="price_other"),
            invoice_line(self.end - 400, proration=True),
            invoice_line(self.end - 300),
        ]
        self.http.return_value = response(self.session)
        self.assertEqual(self.notify(), 200)
        self.assertEqual(services.entitlement(self.user).expires_at, datetime.fromtimestamp(self.end - 300, UTC))

    def test_no_matching_charge_does_not_grant(self):
        self.sub["latest_invoice"]["lines"]["data"] = [
            {"parent": None, "pricing": None},
            invoice_line(self.end, item="si_other"),
            invoice_line(self.end, price_id="price_other"),
            invoice_line(self.end, proration=True),
        ]
        self.http.return_value = response(self.session)
        self.assertEqual(self.notify(), 200)
        self.assertIsNone(services.entitlement(self.user))
        self.issue.assert_not_called()
        self.revoke.assert_not_called()

    def test_subscription_charge_on_next_invoice_page(self):
        self.sub["latest_invoice"]["lines"] = {"data": [{"id": "il_first"}], "has_more": True}
        self.http.side_effect = [
            response(self.session),
            response({"object": "list", "data": [invoice_line(self.end)], "has_more": False}),
        ]
        self.assertEqual(self.notify(), 200)
        self.assertIsNotNone(services.entitlement(self.user))
        request = urlsplit(self.http.call_args.args[1])
        self.assertEqual(request.path, "/v1/invoices/in_1/lines")
        self.assertEqual(parse_qs(request.query)["starting_after"], ["il_first"])

    def test_trial_ends_at_earliest_cutoff_and_never_repeats_after_cancellation(self):
        self.sub["metadata"]["trial_days"] = "7"
        self.sub.update(
            status="trialing", trial_start=self.end - 86400,
            trial_end=self.end - 10, cancel_at=self.end - 20, latest_invoice=None,
        )
        self.http.return_value = response(self.session)
        self.assertEqual(self.notify(), 200)
        current = services.entitlement(self.user)
        self.assertEqual(current.status, "trialing")
        self.assertTrue(current.cancel_at_period_end)
        self.assertEqual(current.expires_at, datetime.fromtimestamp(self.end - 20, UTC))
        self.sub["status"] = "canceled"
        self.http.return_value = response(self.sub)
        self.assertEqual(self.notify("evt_cancel", "customer.subscription.deleted"), 200)
        self.assertTrue(services.trial_used(self.user))
        self.http.side_effect = [
            response(price()),
            response({"object": "checkout.session", "id": "cs_2", "url": "https://checkout.stripe.com/2"}),
        ]
        services.checkout_url(self.user, "usd", "en")
        self.assertNotIn("subscription_data[trial_period_days]", parse_qs(self.http.call_args.args[3]))

    def test_trial_must_be_configured_for_this_checkout(self):
        self.sub["metadata"]["trial_days"] = "0"
        self.sub.update(status="trialing", trial_start=self.end - 86400, trial_end=self.end)
        self.http.return_value = response(self.session)
        self.assertEqual(self.notify(), 200)
        self.assertIsNone(services.entitlement(self.user))
        self.issue.assert_not_called()

    def test_pending_then_paid_renewal_and_past_due(self):
        self.http.return_value = response(self.session)
        self.assertEqual(self.notify(), 200)
        key = licenses.display_key(License.objects.get(user=self.user))
        invoice = self.sub["latest_invoice"]
        invoice.update(status="draft", amount_paid=0)
        self.sub["items"]["data"][0]["current_period_end"] += 86400
        self.http.return_value = response(self.sub)
        self.assertEqual(self.notify("evt_draft", "customer.subscription.updated"), 200)
        self.assertIsNone(services.entitlement(self.user))
        self.revoke.assert_not_called()
        invoice.update(status="paid", amount_paid=999)
        invoice["lines"]["data"][0]["period"]["end"] += 86400
        self.http.return_value = response(self.sub)
        self.assertEqual(self.notify("evt_paid", "invoice.paid"), 200)
        self.assertEqual(licenses.display_key(License.objects.get(user=self.user)), key)
        self.assertEqual(services.entitlement(self.user).expires_at, datetime.fromtimestamp(self.end + 86400, UTC))
        self.sub["status"] = "past_due"
        self.http.return_value = response(self.sub)
        self.assertEqual(self.notify("evt_failed", "invoice.payment_failed"), 200)
        self.assertIsNone(services.entitlement(self.user))
        self.revoke.assert_called_once_with(self.user)

    def test_expiry_is_enforced_even_without_webhook(self):
        self.row.status = "active"
        self.row.expires_at = datetime.fromtimestamp(time.time() - 10, UTC)
        self.row.save()
        self.assertIsNone(services.entitlement(self.user))

    def test_wrong_customer_and_api_errors_roll_back_receipt_for_retry(self):
        self.http.side_effect = [
            response({**self.session, "customer": "cus_other"}),
            stripe.APIConnectionError("Unavailable"),
            response(self.session),
        ]
        for _ in range(2):
            self.assertEqual(self.notify(), 503)
            self.assertFalse(WebhookReceipt.objects.exists())
            self.issue.assert_not_called()
        self.assertEqual(self.notify(), 200)
        self.issue.assert_called_once_with(self.user)

    def test_wrong_price_amount_currency_or_period_do_not_grant_access(self):
        for i, bad_price in enumerate((
            {"id": "price_unknown"}, {"currency": "thb"}, {"unit_amount": 100},
            {"recurring": {"interval": "year", "interval_count": 1, "usage_type": "licensed"}},
        )):
            with self.subTest(bad_price=bad_price):
                self.sub["items"]["data"][0]["price"] = {**price(), **bad_price}
                self.http.return_value = response(self.sub if i else self.session)
                self.assertEqual(self.notify(f"evt_{i}"), 200)
                self.assertIsNone(services.entitlement(self.user))
                self.issue.assert_not_called()

    def sweep(self, *args, **options):
        self.out, self.err = StringIO(), StringIO()
        with patch("billing.management.commands.reconcile_billing.sleep"):
            call_command("reconcile_billing", *args, stdout=self.out, stderr=self.err, **options)
        return self.out.getvalue()

    def test_full_refund_revokes_existing_devices_until_a_new_paid_period(self):
        self.http.return_value = response(self.session)
        self.assertEqual(self.notify(), 200)
        request = urlsplit(self.payments.call_args.args[1])
        query = parse_qs(request.query)
        self.assertEqual(query["invoice"], ["in_1"])
        self.assertEqual(query["status"], ["paid"])
        self.assertEqual(query["expand[0]"], ["data.payment.payment_intent.latest_charge"])
        self.assertEqual(query["expand[1]"], ["data.payment.charge"])
        original = License.objects.get(user=self.user)
        Device.objects.create(license=original, identity="home", name="Home", token_digest="token")
        self.http.return_value = response(self.sub)
        self.charge.update(refunded=True, amount_refunded=999)
        self.assertEqual(self.notify("evt_refund", "charge.refunded"), 200)
        self.assertEqual(self.notify("evt_old", "invoice.paid"), 200)
        self.assertEqual(services.subscription_for(self.user).status, "refunded")
        self.assertIsNone(services.entitlement(self.user))
        self.assertFalse(License.objects.exists())
        self.assertFalse(Device.objects.exists())
        self.issue.assert_called_once()

        # A later paid invoice with its own charge recovers with a new key.
        self.sub["latest_invoice"].update(id="in_2", lines={"data": [invoice_line(self.end + 86400)]})
        self.sub["items"]["data"][0]["current_period_end"] += 86400
        self.payment.update(invoice="in_2")
        self.charge.update(id="ch_2", refunded=False, amount_refunded=0)
        self.http.return_value = response(self.sub)
        self.assertEqual(self.notify("evt_new", "invoice.paid"), 200)
        self.assertNotEqual(License.objects.get().seed, original.seed)
        self.assertIsNotNone(services.entitlement(self.user))
        self.assertFalse(Device.objects.exists())
        self.assertEqual(self.notify("evt_late", "charge.refunded", payload={"customer": "cus_1", "id": "ch_1"}), 200)
        self.assertIsNotNone(services.entitlement(self.user))

    def test_partial_refund_keeps_access_and_failed_refund_can_recover(self):
        self.payment["payment"] = {"type": "charge", "charge": self.charge}
        self.http.return_value = response(self.session)
        self.assertEqual(self.notify(), 200)
        original = License.objects.get()
        self.http.return_value = response(self.sub)
        self.charge.update(amount_refunded=250)
        self.assertEqual(self.notify("evt_partial", "charge.refunded"), 200)
        self.assertEqual(License.objects.get().seed, original.seed)
        self.assertIsNotNone(services.entitlement(self.user))
        self.charge.update(refunded=True, amount_refunded=999)
        self.assertEqual(self.notify("evt_full", "charge.refunded"), 200)
        self.assertIsNone(services.entitlement(self.user))
        self.charge.update(refunded=False, amount_refunded=250)
        self.http.side_effect = [response(self.charge), response(self.sub)]
        self.assertEqual(self.notify("evt_failed", "refund.failed", payload={"charge": "ch_1"}), 200)
        self.assertNotEqual(License.objects.get().seed, original.seed)
        self.assertIsNotNone(services.entitlement(self.user))

    def test_dispute_without_customer_blocks_until_stripe_confirms_a_win(self):
        self.http.return_value = response(self.session)
        self.assertEqual(self.notify(), 200)
        original = License.objects.get()
        self.charge.update(disputed=True)
        dispute = {"object": "dispute", "id": "dp_1", "charge": "ch_1"}
        # Only the current Stripe response decides access, even on a contradictory event payload.
        for i, state in enumerate(("needs_response", "lost", "won")):
            self.http.side_effect = [response(self.charge), response(self.sub)]
            self.disputes.return_value = response({
                "object": "list", "data": [{**dispute, "status": state}], "has_more": False,
            })
            kind = "charge.dispute.created" if i == 0 else "charge.dispute.closed"
            payload = {**dispute, "status": "lost" if state == "won" else "won"}
            self.assertEqual(self.notify(f"evt_dp{i}", kind, payload=payload), 200)
            self.assertEqual(urlsplit(self.http.call_args_list[-2].args[1]).path, "/v1/charges/ch_1")
            self.assertEqual(parse_qs(urlsplit(self.disputes.call_args.args[1]).query)["charge"], ["ch_1"])
            self.assertEqual(bool(services.entitlement(self.user)), state == "won")
            self.assertEqual(License.objects.exists(), state == "won")
            # Retrying this event skips even the charge lookup.
            self.assertEqual(self.notify(f"evt_dp{i}", kind, payload=payload), 200)
        self.assertNotEqual(License.objects.get().seed, original.seed)

    def test_failed_dispute_resolution_does_not_consume_event(self):
        self.charge.update(disputed=True)
        payload = {"charge": "ch_1"}
        self.http.side_effect = [stripe.APIConnectionError("offline"), response(self.charge), response(self.session)]
        self.disputes.side_effect = stripe.APIConnectionError("offline")
        for _ in range(2):
            self.assertEqual(self.notify(kind="charge.dispute.created", payload=payload), 503)
            self.assertFalse(WebhookReceipt.objects.exists())
        self.issue.assert_not_called()

    def test_only_verified_current_invoice_card_payments_can_grant(self):
        self.http.return_value = response(self.session)
        for overrides in (
            {"invoice": "in_other"}, {"currency": "thb"}, {"status": "open"},
            {"payment": {"type": "payment_intent", "payment_intent": "pi_unexpanded"}},
            {"payment": {"type": "charge", "charge": {**self.charge, "customer": "cus_other"}}},
        ):
            with self.subTest(fields=overrides):
                self.payments.side_effect = [response({"object": "list", "data": [{**self.payment, **overrides}]})]
                self.assertEqual(self.notify(), 503)
                self.assertFalse(WebhookReceipt.objects.exists())
        self.payments.side_effect = [response({"object": "list", "data": []})]
        self.assertEqual(self.notify(), 503)
        self.payments.side_effect = [response({
            "object": "list", "data": [{**self.payment, "payment": {"type": "payment_record"}}],
        })]
        self.assertEqual(self.notify(), 200)
        self.assertEqual(services.subscription_for(self.user).status, "unsupported_payment")
        self.issue.assert_not_called()

    def test_recovery_backfills_missed_checkout_then_missed_cancellation(self):
        self.http.return_value = response(self.session)
        self.assertIn("checked=1 changed=1 failed=0", self.sweep())
        self.assertIsNotNone(services.entitlement(self.user))
        self.row.refresh_from_db()
        self.assertTrue(self.row.last_reconciled_at)
        self.assertLessEqual(self.row.next_reconcile_at, self.row.expires_at)
        self.assertIn("checked=0", self.sweep())
        self.http.assert_called_once()
        self.http.return_value = response({**self.sub, "status": "canceled"})
        self.assertIn("changed=1", self.sweep("--subscription", str(self.row.pk)))
        self.assertFalse(License.objects.exists())
        self.assertIsNone(services.entitlement(self.user))
        self.assertIn("checked=0", self.sweep())
        self.assertFalse(WebhookReceipt.objects.exists())
        self.http.return_value = response(self.sub)
        self.assertEqual(self.notify("evt_stale", "invoice.paid"), 503)
        self.assertIsNone(services.entitlement(self.user))

    def test_recovery_opens_and_expires_checkout_without_consuming_trial(self):
        self.http.return_value = response({**self.session, "status": "open", "subscription": None})
        self.assertIn("checked=1", self.sweep())
        self.row.refresh_from_db()
        self.assertEqual(self.row.checkout_id, "cs_1")
        self.assertFalse(self.row.trial_used)
        self.assertIn("checked=0", self.sweep())
        self.http.return_value = response({**self.session, "status": "expired", "subscription": None})
        self.assertEqual(self.notify("evt_expire", "checkout.session.expired"), 200)
        self.row.refresh_from_db()
        self.assertFalse(self.row.checkout_id)
        self.assertFalse(self.row.trial_used)
        self.assertEqual(self.row.status, "checkout_expired")
        self.assertIn("checked=0", self.sweep())
        self.assertIsNone(services.entitlement(self.user))
        self.issue.assert_not_called()

    def test_trial_rechecked_at_deadline_and_revoked_after_failed_renewal(self):
        self.sub["metadata"]["trial_days"] = "7"
        self.sub.update(status="trialing", trial_start=self.end - 86400, trial_end=self.end - 86000)
        self.http.return_value = response(self.session)
        self.sweep()
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "trialing")
        self.assertEqual(self.row.next_reconcile_at, self.row.expires_at)
        self.payments.assert_not_called()
        self.row.next_reconcile_at = timezone.now() - timedelta(seconds=1)
        self.row.save()
        self.http.return_value = response({**self.sub, "status": "past_due"})
        self.assertIn("checked=1 changed=1", self.sweep())
        self.assertFalse(License.objects.exists())
        self.assertIsNone(services.entitlement(self.user))

    def test_recovery_api_failure_backoff_never_extends_access_and_resets_on_success(self):
        self.http.return_value = response(self.session)
        self.assertEqual(self.notify(), 200)
        self.row.refresh_from_db()
        previous = self.row.last_reconciled_at, self.row.expires_at
        self.http.side_effect = stripe.APIConnectionError("do not log this")
        for failures in [1, 2]:
            before = timezone.now()
            with self.assertRaises(CommandError):
                self.sweep("--subscription", str(self.row.pk))
            self.assertNotIn("do not log this", self.err.getvalue())
            self.row.refresh_from_db()
            self.assertEqual(self.row.reconcile_failures, failures)
            self.assertGreaterEqual(self.row.next_reconcile_at, before + timedelta(minutes=failures))
            self.assertEqual((self.row.last_reconciled_at, self.row.expires_at), previous)
            self.assertIn("checked=0", self.sweep())
        self.http.side_effect = None
        self.http.return_value = response(self.sub)
        self.assertEqual(self.notify("evt_retry", "invoice.paid"), 200)
        self.row.refresh_from_db()
        self.assertEqual(self.row.reconcile_failures, 0)
        self.assertIsNotNone(services.entitlement(self.user))

    def test_worker_rate_limit_stops_batch_and_skips_local_previews(self):
        other = get_user_model().objects.create_user(username="other")
        Subscription.objects.create(user=other, customer_id="cus_other", checkout_id="cs_other")
        preview = get_user_model().objects.create_user(username="preview")
        local = Subscription.objects.create(user=preview, subscription_id="local-preview")
        self.http.side_effect = stripe.RateLimitError("limited")
        with self.assertRaises(CommandError):
            self.sweep()
        self.http.assert_called_once()
        self.assertIn("checked=1 changed=0 failed=1", self.out.getvalue())
        with self.assertRaises(CommandError):
            self.sweep("--subscription", str(local.pk))
        self.http.assert_called_once()

    def test_missed_refund_then_trial_reset_cannot_revive_the_subscription(self):
        self.http.return_value = response(self.session)
        self.assertEqual(self.notify(), 200)
        self.http.return_value = response(self.sub)
        self.charge.update(refunded=True, amount_refunded=999)
        self.sweep("--subscription", str(self.row.pk))
        self.assertEqual(services.subscription_for(self.user).status, "refunded")
        self.assertFalse(License.objects.exists())
        self.sub["metadata"]["trial_days"] = "7"
        self.sub.update(status="trialing", trial_start=self.end - 86400, trial_end=self.end)
        self.http.return_value = response(self.sub)
        self.assertEqual(self.notify("evt_trial", "customer.subscription.updated"), 200)
        self.assertEqual(services.subscription_for(self.user).status, "invalid_trial")
        self.assertIsNone(services.entitlement(self.user))
        self.assertFalse(License.objects.exists())

    def test_batch_failure_does_not_rollback_another_subscription(self):
        other = get_user_model().objects.create_user(username="other")
        bad = Subscription.objects.create(user=other, customer_id="cus_other", checkout_id="cs_other")
        self.row.next_reconcile_at = timezone.now() - timedelta(minutes=1)
        self.row.save()
        self.http.side_effect = [stripe.APIConnectionError("unreachable"), response(self.session)]
        with self.assertRaises(CommandError):
            self.sweep()
        self.assertIn("checked=2 changed=1 failed=1", self.out.getvalue())
        self.assertIsNotNone(services.entitlement(self.user))
        self.assertTrue(License.objects.filter(user=self.user).exists())
        bad.refresh_from_db()
        self.assertEqual(bad.reconcile_failures, 1)
        self.assertEqual(bad.checkout_id, "cs_other")

    def test_budget_and_batch_size_limit_requests(self):
        other = get_user_model().objects.create_user(username="other")
        Subscription.objects.create(user=other, customer_id="cus_other", checkout_id="cs_other",
                                    next_reconcile_at=timezone.now() - timedelta(seconds=1))
        self.http.return_value = response(self.session)
        with patch("billing.management.commands.reconcile_billing.monotonic", side_effect=[0, 31]):
            self.assertIn("checked=0", self.sweep("--budget", "30"))
        self.http.assert_not_called()
        self.assertIn("checked=1", self.sweep("--limit", "1"))
        self.http.assert_called_once()

    def test_reminder_scheduled_for_72_hours_before_expiry_and_sent_once(self):
        end = int(time.time()) + 7 * 86400
        self.sub["items"]["data"][0]["current_period_end"] = end
        self.sub["metadata"]["trial_days"] = "7"
        self.sub.update(status="trialing", trial_start=end - 7 * 86400, trial_end=end)
        self.http.return_value = response(self.session)
        self.assertEqual(self.notify(), 200)
        note = BillingNotice.objects.get()
        self.assertEqual(note.due_at, datetime.fromtimestamp(end, UTC) - timedelta(hours=72))
        self.assertEqual(notices.deliver_due(), 0)
        self.assertEqual(len(mail.outbox), 0)
        self.http.return_value = response(self.sub)
        with patch("django.utils.timezone.now", return_value=note.due_at):
            services.reconcile("evt_check", "cus_1")
            self.assertEqual(notices.deliver_due(), 0)
            services.reconcile("evt_again", "cus_1")
            self.assertEqual(notices.deliver_due(), 0)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.user.email])
        self.assertIn("USD 9.99", mail.outbox[0].body)
        self.assertIn("UTC", mail.outbox[0].body)
        self.assertIn("https://app.example.com/account/", mail.outbox[0].body)
        self.assertNotIn("EAFK-", mail.outbox[0].body)
        self.assertNotIn("cus_1", mail.outbox[0].body)

    def test_thai_cancel_suppresses_reminder_then_actual_end(self):
        self.row.checkout_locale = "th"
        self.row.save()
        self.sub["metadata"]["trial_days"] = "7"
        self.sub.update(status="trialing", trial_start=self.end - 86400, trial_end=self.end)
        self.http.return_value = response(self.session)
        self.assertEqual(self.notify(), 200)
        self.sub["cancel_at_period_end"] = True
        self.http.return_value = response(self.sub)
        self.assertEqual(self.notify("evt_cancel", "customer.subscription.updated"), 200)
        self.assertEqual(notices.deliver_due(), 0)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("ยกเลิก", mail.outbox[0].subject)
        self.assertIn("เวลาไทย", mail.outbox[0].body)
        self.http.return_value = response({**self.sub, "status": "canceled"})
        self.assertEqual(self.notify("evt_done", "customer.subscription.deleted"), 200)
        self.assertEqual(self.notify("evt_late", "customer.subscription.updated"), 200)
        self.assertEqual(notices.deliver_due(), 0)
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("สิ้นสุดแล้ว", mail.outbox[1].subject)

    def test_legacy_trial_email_uses_checkout_price_and_thai_language(self):
        self.row.checkout_locale = "th"
        self.row.currency, self.row.price_id, self.row.unit_amount = "thb", "price_old", 29900
        self.row.save()
        self.sub["metadata"]["trial_days"] = "7"
        self.sub.update(status="trialing", currency="thb", trial_start=self.end - 86400, trial_end=self.end)
        self.sub["items"]["data"][0]["price"].update(currency="thb", id="price_old", unit_amount=29900)
        self.session["currency"] = "thb"
        self.http.return_value = response(self.session)
        self.assertEqual(self.notify(), 200)
        self.assertEqual(notices.deliver_due(), 0)
        self.assertIn("ทดลองใช้", mail.outbox[0].subject)
        self.assertIn("THB 299.00", mail.outbox[0].body)

    def test_only_first_payment_failure_and_real_recovery_generate_mail(self):
        self.http.return_value = response(self.session)
        self.assertEqual(self.notify(), 200)
        self.assertEqual(self.notify(), 200)
        self.assertEqual(notices.deliver_due(), 0)
        self.assertIn("has started", mail.outbox[0].subject)
        for i, status in enumerate(("draft", "paid")):
            self.sub["latest_invoice"]["status"] = status
            self.http.return_value = response(self.sub)
            self.assertEqual(self.notify(f"evt_renew{i}", "customer.subscription.updated"), 200)
            self.assertEqual(notices.deliver_due(), 0)
        self.assertEqual(len(mail.outbox), 1)
        for status in ("past_due", "unpaid", "active", "active"):
            self.http.return_value = response({**self.sub, "status": status})
            self.assertEqual(self.notify(f"evt_{uuid4()}", "customer.subscription.updated"), 200)
            self.assertEqual(notices.deliver_due(), 0)
        self.assertEqual(len(mail.outbox), 3)
        self.assertIn("failed", mail.outbox[1].subject)
        self.assertIn("restored", mail.outbox[2].subject)

    def test_old_failure_and_undone_cancellation_cannot_send_after_recovery(self):
        self.http.return_value = response(self.session)
        self.assertEqual(self.notify(), 200)
        for i, update in enumerate(({"status": "past_due"}, {}, {"cancel_at_period_end": True}, {})):
            self.http.return_value = response({**self.sub, **update})
            self.assertEqual(self.notify(f"evt_{i}", "customer.subscription.updated"), 200)
        self.assertEqual(notices.deliver_due(), 0)
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(BillingNotice.objects.filter(finished_at__isnull=True).exists())

    def test_notice_retry_budget_and_bounded_retention(self):
        self.http.return_value = response(self.session)
        self.assertEqual(self.notify(), 200)
        self.assertEqual(notices.deliver_due(budget=0), 0)
        self.assertEqual(notices.deliver_due(limit=0), 0)
        with patch("billing.notices.send_mail", side_effect=[SMTPException("private"), 0]) as send:
            before = timezone.now()
            self.assertEqual(notices.deliver_due(), 1)
            note = BillingNotice.objects.get()
            self.assertGreaterEqual(note.due_at, before + timedelta(minutes=1))
            self.assertEqual(notices.deliver_due(), 0)
            self.assertEqual(send.call_count, 1)
            with patch("django.utils.timezone.now", return_value=note.due_at):
                self.assertEqual(notices.deliver_due(), 1)
            previous_due = note.due_at
            note.refresh_from_db()
            self.assertEqual(note.due_at, previous_due + timedelta(minutes=2))
        with patch("django.utils.timezone.now", return_value=note.due_at):
            self.assertEqual(notices.deliver_due(), 0)
        note.refresh_from_db()
        self.assertTrue(note.sent)
        self.assertEqual(len(mail.outbox), 1)
        BillingNotice.objects.update(finished_at=timezone.now() - timedelta(days=36))
        self.assertEqual(notices.deliver_due(), 0)
        self.assertFalse(BillingNotice.objects.exists())
        self.http.return_value = response(self.sub)
        self.assertEqual(self.notify("evt_replay", "invoice.paid"), 200)
        self.assertFalse(BillingNotice.objects.exists())

    def test_notice_rollback_synthetic_and_stale_accounts(self):
        self.http.return_value = response(self.session)
        self.issue.side_effect = services.BillingUnavailable
        self.assertEqual(self.notify(), 503)
        self.assertFalse(BillingNotice.objects.exists())
        self.issue.side_effect = None
        self.assertEqual(self.notify(), 200)
        Subscription.objects.update(reconcile_failures=1)
        self.assertEqual(notices.deliver_due(), 0)
        note = BillingNotice.objects.get()
        self.assertIsNone(note.finished_at)
        Subscription.objects.update(reconcile_failures=0, subscription_id="local-preview")
        with patch("django.utils.timezone.now", return_value=note.due_at):
            self.assertEqual(notices.deliver_due(), 0)
        self.assertEqual(len(mail.outbox), 0)
        note.refresh_from_db()
        self.assertIsNotNone(note.finished_at)
        self.assertFalse(note.sent)

    def test_expired_notice_and_new_checkout_drop_unsent_mail(self):
        self.http.return_value = response(self.session)
        self.assertEqual(self.notify(), 200)
        note = BillingNotice.objects.get()
        with patch("django.utils.timezone.now", return_value=note.deadline):
            notices.deliver_due()
        note.refresh_from_db()
        self.assertFalse(note.sent)
        self.assertIsNotNone(note.finished_at)
        self.http.return_value = response({**self.sub, "status": "canceled"})
        self.assertEqual(self.notify("evt_end", "customer.subscription.deleted"), 200)
        self.assertTrue(BillingNotice.objects.filter(kind="ended", finished_at__isnull=True).exists())
        self.http.side_effect = [
            response(price()),
            response({"object": "checkout.session", "id": "cs_new", "url": "https://checkout.stripe.com/2"}),
        ]
        services.checkout_url(self.user, "usd", "en")
        self.assertEqual(notices.deliver_due(), 0)
        self.assertFalse(BillingNotice.objects.filter(finished_at__isnull=True).exists())
        self.assertEqual(len(mail.outbox), 0)


@skipUnlessDBFeature("has_select_for_update_skip_locked")
@override_settings(STRIPE_SECRET_KEY="sk_test_local")
class WorkerLockTests(TransactionTestCase):
    @staticmethod
    def check_locked():
        try:
            out = StringIO()
            call_command("reconcile_billing", stdout=out)
            return out.getvalue()
        finally:
            connections.close_all()

    def test_worker_skips_concurrent_webhook_lock_without_contacting_stripe(self):
        user = get_user_model().objects.create_user(username="locked")
        row = Subscription.objects.create(user=user, customer_id="cus_locked", checkout_id="cs_locked")
        with patch.object(stripe.RequestsClient, "request") as http, ThreadPoolExecutor(1) as pool:
            with transaction.atomic():
                Subscription.objects.select_for_update().get(pk=row.pk)
                self.assertIn("checked=0", pool.submit(self.check_locked).result(timeout=5))
            http.assert_not_called()
