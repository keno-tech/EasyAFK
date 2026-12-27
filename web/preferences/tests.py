import json
import sys
from datetime import timedelta
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from accounts import licenses
from billing.models import Subscription
from .models import DashboardPreferences


URL = "/api/v1/preferences/"
SETTINGS = dict(language="th", sort="recent", filter="stopped", width=24, hide_list=True)
SAVE = {"action": "save", "preferences": SETTINGS}
RESTORE = {"action": "restore"}
DELETE = {"action": "delete"}


def subscribe(name):
    user = User.objects.create_user(username=name)
    Subscription.objects.create(user=user, status="active", expires_at=timezone.now() + timedelta(days=1))
    return licenses.ensure_license(user)


def link(license):
    response = Client(enforce_csrf_checks=True).post("/api/v1/activate/", {
        "key": licenses.display_key(license), "device_id": str(uuid4()), "name": "Test PC",
    }, content_type="application/json")
    return response.json()["token"]


@override_settings(DEVICE_LIMIT=2)
class PreferencesTests(TestCase):
    def setUp(self):
        self.license = subscribe("subscriber")
        self.token = link(self.license)
        self.client = Client(enforce_csrf_checks=True)

    def post(self, body, token=None, content_type="application/json"):
        return self.client.post(URL, body, content_type=content_type,
                                HTTP_AUTHORIZATION="Bearer " + (token or self.token))

    def test_linked_devices_share_one_replaceable_backup(self):
        other = link(self.license)
        self.assertEqual(self.post(RESTORE).json(), {"preferences": None})
        self.assertFalse(DashboardPreferences.objects.exists())
        self.assertEqual(self.post(SAVE).json(), {"ok": True})
        response = self.post(RESTORE, other)
        self.assertEqual(response.json(), {"preferences": SETTINGS})
        self.assertIn("no-store", response["Cache-Control"])
        self.assertFalse(response.cookies)
        new = dict(language="en", sort="game", filter="running", width=None, hide_list=False)
        self.assertEqual(self.post(dict(SAVE, preferences=new), other).status_code, 200)
        self.assertEqual(DashboardPreferences.objects.count(), 1)
        self.assertEqual(self.post(RESTORE).json(), {"preferences": new})
        self.assertEqual(self.post(DELETE, other).json(), {"ok": True})
        self.assertEqual(self.post(DELETE).json(), {"ok": True})
        self.assertEqual(self.post(RESTORE).json(), {"preferences": None})

    def test_bearer_is_the_only_authority(self):
        self.client.force_login(self.license.user)
        self.assertEqual(self.post(SAVE).status_code, 200)
        stranger = link(subscribe("other"))
        self.assertEqual(self.post(RESTORE, stranger).json(), {"preferences": None})
        self.assertEqual(self.post(DELETE, stranger).status_code, 200)
        for body in (SAVE, RESTORE, DELETE):
            self.assertEqual(self.client.post(URL, body, content_type="application/json").status_code, 401)
            self.assertEqual(self.post(body, "a" * 43).status_code, 401)
            self.assertEqual(self.post(body, self.token + "!").status_code, 401)
        self.assertEqual(self.post(RESTORE).json(), {"preferences": SETTINGS})
        self.assertEqual(self.client.get(URL).status_code, 405)

    def test_entitlement_rechecked_for_each_action(self):
        Subscription.objects.update(status="trialing")
        self.assertEqual(self.post(SAVE).status_code, 200)
        for change in ({"status": "past_due"}, {"status": "active", "expires_at": timezone.now()}):
            Subscription.objects.update(**change)
            for body in (SAVE, RESTORE, DELETE):
                self.assertEqual(self.post(body).status_code, 403)
        Subscription.objects.update(expires_at=timezone.now() + timedelta(days=1))
        User.objects.update(is_active=False)
        self.assertEqual(self.post(RESTORE).status_code, 403)
        self.assertTrue(DashboardPreferences.objects.exists())

    def test_unlink_rotation_and_revocation(self):
        self.post(SAVE)
        self.client.post("/api/v1/deactivate/", {}, content_type="application/json",
                         HTTP_AUTHORIZATION="Bearer " + self.token)
        self.assertEqual(self.post(RESTORE).status_code, 401)
        previous = link(self.license)
        licenses.rotate(self.license)
        self.assertEqual(self.post(DELETE, previous).status_code, 401)
        self.assertEqual(self.post(RESTORE, link(self.license)).json(), {"preferences": SETTINGS})
        licenses.revoke_license(self.license.user)
        self.assertFalse(DashboardPreferences.objects.exists())

    def test_rejects_extra_fields_malformed_json_wrong_types_and_oversized_input(self):
        self.post(SAVE)
        for body in (
            [], "null", "{", b"\xff", {"action": "reset"}, dict(RESTORE, user_id=42),
            dict(DELETE, preferences=SETTINGS), dict(SAVE, cookie="private"),
            {"action": "save"}, dict(SAVE, preferences=None), dict(SAVE, preferences={"language": "en"}),
            '{"action":"save","action":"delete"}', " " * 512 + json.dumps(DELETE),
            json.dumps(SAVE).replace('"th"', '"secret","language":"th"'),
        ):
            with self.subTest(body=body):
                self.assertEqual(self.post(body).status_code, 400)
        for change in (
            dict(names=["private"]), dict(profile="private"), dict(language="th-TH"), dict(sort=["name"]),
            dict(filter="secret"), dict(width=3), dict(width=25), dict(width=4.0), dict(width=False),
            dict(hide_list=1), dict(hide_list=None),
        ):
            with self.subTest(change=change):
                body = dict(SAVE, preferences=dict(SETTINGS, **change))
                self.assertEqual(self.post(body).status_code, 400)
        self.assertEqual(self.post(json.dumps(DELETE), content_type="text/plain").status_code, 400)
        self.assertEqual(self.post(RESTORE).json(), {"preferences": SETTINGS})

    @patch("preferences.views.limited", return_value=True)
    def test_rate_limit(self, limited):
        response = self.post(SAVE)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json(), {"error": "rate_limited"})
        self.assertFalse(DashboardPreferences.objects.exists())


DASHBOARD = Path(__file__).resolve().parents[2] / "dashboard"


@skipUnless(DASHBOARD.is_dir(), "Requires the desktop source tree")
class DesktopTests(TestCase):
    def setUp(self):
        with patch.object(sys, "path", [str(DASHBOARD), *sys.path]):
            import cloud_preferences
        self.handle = cloud_preferences.handle
        self.post = self.enterContext(patch.object(cloud_preferences.subscription, "post"))
        self.access = SimpleNamespace(lock=Lock(), token="T" * 43, origin="https://service.invalid",
                                      allowed=Mock(return_value=True))

    def call(self, body):
        return self.handle(self.access, dict(body, op="preferences"))

    def test_round_trip_via_the_real_view_without_network(self):
        self.access.token = link(subscribe("sample"))

        def local_post(origin, endpoint, payload, token):
            self.assertTrue(self.access.lock.locked())
            self.assertEqual((origin, endpoint, token), (self.access.origin, "preferences", self.access.token))
            return self.client.post(f"/api/v1/{endpoint}/", payload, content_type="application/json",
                                    HTTP_AUTHORIZATION="Bearer " + token).json()

        self.post.side_effect = local_post
        self.assertEqual(self.call(SAVE), {"ok": True})
        self.post.assert_called_once_with(self.access.origin, "preferences", SAVE, self.access.token)
        self.assertEqual(self.call(RESTORE), {"preferences": SETTINGS})
        self.assertEqual(self.call(DELETE), {"ok": True})
        self.assertEqual(self.call(RESTORE), {"problem": "empty"})

    def test_community_unlinked_and_expired_never_contact_service(self):
        for origin, token, allowed in ((None, "", True), ("", "", False), (self.access.origin, "", True),
                                       (self.access.origin, self.access.token, False)):
            self.access.origin, self.access.token = origin, token
            self.access.allowed.return_value = allowed
            self.assertEqual(self.call(SAVE), {"problem": "inactive"})
        self.post.assert_not_called()

    def test_rejects_surplus_keys_and_untrusted_values_before_upload(self):
        for body in (
            dict(SAVE, token="private"), dict(DELETE, cookie="private"), dict(RESTORE, id=1),
            {"action": "upload"}, dict(SAVE, preferences=[]),
            *(dict(SAVE, preferences=dict(SETTINGS, **change)) for change in (
                dict(names=["secret"]), dict(client_id=1), dict(width=25), dict(width=4.0),
                dict(language="password"), dict(sort="secret"), dict(filter={"profile": 1}), dict(hide_list=0),
            )),
        ):
            with self.subTest(body=body), self.assertRaises(ValueError):
                self.call(body)
        self.post.assert_not_called()

    def test_no_untrusted_response_or_token_reaches_dashboard(self):
        for body, response in (
            (SAVE, {"ok": 1}), (DELETE, {"ok": True, "token": self.access.token}),
            (RESTORE, {"error": self.access.token}), (RESTORE, {"preferences": SETTINGS, "key": "secret"}),
            (RESTORE, {"preferences": dict(SETTINGS, language=self.access.token)}),
            (RESTORE, {"preferences": dict(SETTINGS, user="private")}),
        ):
            self.post.return_value = response
            self.assertEqual(self.call(body), {"problem": "unavailable"})
        for problem in ("invalid_token", "inactive", "rate_limited"):
            self.post.return_value = {"error": problem}
            self.assertEqual(self.call(RESTORE), {"problem": problem})
