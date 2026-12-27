from datetime import timedelta
import json
from pathlib import Path
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch

from django.test import Client, TestCase
from django.utils import timezone

from .releases import DOWNLOADS
from .tests import activate, make_plan, write_test_release


class UpdateEndpointTests(TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.enterContext(self.settings(DOWNLOAD_DIR=self.root))
        write_test_release(self.root)
        self.manifest = self.root / "release.json"
        self.release = json.loads(self.manifest.read_bytes())
        self.release["version"] = "1.10.0"
        self.manifest.write_text(json.dumps(self.release))
        self.user, self.plan, key = make_plan()
        self.client = Client(enforce_csrf_checks=True)
        self.token = activate(self.client, key).json()["token"]

    def check(self):
        return self.client.post("/api/v1/updates/", {}, content_type="application/json",
                                HTTP_AUTHORIZATION="Bearer " + self.token)

    def test_only_version_disclosed_for_active_trial_or_paid_device(self):
        for status in ("trialing", "active"):
            self.plan.status = status
            self.plan.save()
            reply = self.check()
            self.assertEqual(reply.json(), {"version": "1.10.0"})
            self.assertIn("no-store", reply["Cache-Control"])
        # This API does not log the browser into the account.
        self.assertEqual(self.client.get("/download/windows/").status_code, 302)

    def test_rejects_sessions_expired_and_revoked_devices_before_reading_release(self):
        with patch("accounts.updates.release_ready") as ready:
            self.client.force_login(self.user)
            self.assertEqual(self.client.get("/api/v1/updates/").status_code, 405)
            self.assertEqual(self.client.post("/api/v1/updates/").status_code, 401)
            self.plan.expires_at = timezone.now() - timedelta(seconds=1)
            self.plan.save()
            self.assertEqual(self.check().status_code, 403)
            self.client.post("/api/v1/deactivate/", HTTP_AUTHORIZATION="Bearer " + self.token)
            self.assertEqual(self.check().status_code, 401)
            ready.assert_not_called()

    def test_missing_tampered_or_wrong_site_release_suppresses_notice(self):
        with self.settings(SITE_URL="https://another.example"):
            self.assertEqual(self.check().json(), {"version": None})
        (self.root / DOWNLOADS["source"]).write_bytes(b"replaced")
        self.assertEqual(self.check().json(), {"version": None})
        self.manifest.unlink()
        self.assertEqual(self.check().json(), {"version": None})

    def test_invalid_or_changing_manifest_is_ignored(self):
        for value in (None, 123, "1.0", "1.2.3-rc1", "1.2.3\n", "https://example.org/", ["1.2.3"]):
            self.manifest.write_text(json.dumps(dict(self.release, version=value)))
            self.assertEqual(self.check().json(), {"version": None})

        def replace_release():
            self.manifest.write_text(json.dumps(self.release))
            return True

        with patch("accounts.updates.release_ready", side_effect=replace_release):
            self.assertEqual(self.check().json(), {"version": None})


DESKTOP = Path(__file__).resolve().parents[2] / "dashboard"


@unittest.skipUnless((DESKTOP / "pro_updates.py").is_file(), "Requires desktop checkout")
class UpdateClientTests(unittest.TestCase):
    origin = "https://pro.example"
    token = "T" * 43

    def setUp(self):
        with patch.object(sys, "path", [str(DESKTOP), *sys.path]):
            import pro_updates
        self.module = pro_updates
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.device = Path(directory.name) / "device.json"
        self.version = self.device.with_name("version.txt")
        self.version.write_text("1.9.0\n")
        self.enterContext(patch.object(pro_updates, "VERSION", self.version))
        self.client = pro_updates.ProUpdates(self.device)
        self.post = Mock(return_value={"version": "1.10.0", "url": "https://untrusted.example/"})

    def run_check(self, client):
        worker = client.check(self.origin, self.token, self.post)
        worker.join(timeout=3)
        self.assertFalse(worker.is_alive())
        return client.latest

    def test_background_check_uses_only_device_transport_and_throttles_across_restarts(self):
        entered, finish = Event(), Event()

        def slow_request(*args):
            entered.set()
            finish.wait(3)
            return self.post.return_value

        self.post.side_effect = slow_request
        worker = self.client.check(self.origin, self.token, self.post)
        try:
            self.assertTrue(entered.wait(2))
            self.assertTrue(worker.is_alive())
            self.assertIsNone(self.client.check(self.origin, self.token, self.post))
            self.assertIsNone(self.run_check(self.module.ProUpdates(self.device)))
        finally:
            finish.set()
            worker.join(timeout=3)
        self.assertEqual(self.client.latest, "1.10.0")
        self.assertEqual(self.run_check(self.module.ProUpdates(self.device)), "1.10.0")
        self.post.assert_called_once_with(self.origin, "updates", {}, self.token)
        saved = self.client.cache.read_bytes()
        self.assertNotIn(self.token.encode(), saved)
        self.assertNotIn(b"untrusted", saved)
        # An upgraded installation compares the cached remote version again.
        self.version.write_text("1.10.0")
        self.assertIsNone(self.run_check(self.module.ProUpdates(self.device)))

    def test_failure_is_throttled_and_next_day_can_retry(self):
        self.post.side_effect = [OSError(), {"version": "2.0.0"}]
        with patch.object(self.module.time, "time", return_value=100):
            self.assertIsNone(self.run_check(self.client))
        with patch.object(self.module.time, "time", return_value=100 + 86399):
            self.assertIsNone(self.run_check(self.module.ProUpdates(self.device)))
            self.assertEqual(self.post.call_count, 1)
        with patch.object(self.module.time, "time", return_value=100 + 86400):
            self.assertEqual(self.run_check(self.client), "2.0.0")

    def test_unconfigured_and_unversioned_builds_make_no_requests(self):
        self.assertIsNone(self.client.check(None, self.token, self.post))
        self.assertIsNone(self.client.check(self.origin, "", self.post))
        self.version.unlink()
        self.assertIsNone(self.run_check(self.client))
        self.post.assert_not_called()

    def test_only_confirmed_access_checks_and_exposes_a_version(self):
        with patch.object(sys, "path", [str(DESKTOP), *sys.path]):
            import subscription
        access = subscription.Subscription(self.origin, self.device)
        self.addCleanup(access.close)
        with patch.object(access, "_heartbeat"):
            access.start()
        access.token = self.token
        expiry = (timezone.now() + timedelta(hours=1)).isoformat()
        replies = [{"error": "inactive"}, {"status": "active", "expires_at": expiry}, {"error": "inactive"}]
        with (patch.object(subscription, "post", side_effect=replies) as post,
              patch.object(access.updates, "check") as check):
            access.updates.latest = "1.10.0"
            self.assertIsNone(access.verify()["update"])
            check.assert_not_called()
            info = access.verify()
            check.assert_called_once_with(self.origin, self.token, post)
            self.assertEqual(info["update"], "1.10.0")
            self.assertNotIn(self.token, json.dumps(info))
            self.assertIsNone(access.verify()["update"])
            self.assertEqual(check.call_count, 1)

    def test_failed_thread_start_does_not_affect_access(self):
        with patch.object(self.module.threading.Thread, "start", side_effect=RuntimeError):
            self.assertIsNone(self.client.check(self.origin, self.token, self.post))
        self.post.assert_not_called()

    def test_bad_metadata_or_older_build_never_prompts(self):
        for value in ("1.8.99", "1.9.0", "1.9.01", "1.9.9.exe", "https://bad.example/", 2, ["2.0.0"]):
            with self.subTest(value=value):
                self.post.return_value = {"version": value}
                self.assertIsNone(self.run_check(self.module.ProUpdates(self.device)))
                self.client.cache.unlink()
