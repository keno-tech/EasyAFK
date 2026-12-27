"""Test desktop activation against a local HTTP fake. No credentials, Docker or internet needed."""
from datetime import datetime, timedelta, timezone
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import subscription
if os.name == "posix":
    import launch
    import server

KEY = "EAFK" + "-ABCDE" * 6
TOKEN = "B" * 43


def grant(status="active", seconds=3600):
    end = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return dict(status=status, expires_at=end.isoformat())


class Service(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, payload, self.headers.get("Authorization")))
        status, data = self.server.answer
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Location", "/other/")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())


def start(test, handler):
    http = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    http.host = f"127.0.0.1:{http.server_port}"
    threading.Thread(target=http.serve_forever, kwargs={"poll_interval": .01}, daemon=True).start()
    test.addCleanup(http.server_close)
    test.addCleanup(http.shutdown)
    return http


class SubscriptionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config" / "activation.json"
        self.http = start(self, Service)
        self.http.requests = []
        self.http.answer = 200, dict(grant("trialing"), token=TOKEN)
        self.origin = "http://" + self.http.host
        self.access = subscription.Subscription(self.origin, self.path)
        self.addCleanup(self.access.close)

    def test_missing_configuration_is_community_but_bad_configuration_locks(self):
        config = self.path.with_name("service-url.txt")
        with patch.dict(os.environ, {}, clear=True), patch.object(subscription, "CONFIG", config):
            access = subscription.Subscription(path=self.path)
            self.assertTrue(access.allowed())
            self.assertFalse(access.info()["enabled"])
            config.parent.mkdir()
            config.write_text(self.origin + "/\n")
            self.assertEqual(subscription.Subscription(path=self.path).info()["account"], self.origin + "/account/")
            for value in ("", "http://external.example", "https://foo@example.com", "https://example.net/test",
                          "ftp://localhost", "http://localhost:70000", "https://example.com#fragment"):
                with patch.dict(os.environ, EASYAFK_SERVICE_URL=value):
                    bad = subscription.Subscription(path=self.path)
                    self.assertEqual(bad.info()["status"], "configuration", value)
                    self.assertFalse(bad.allowed())
                    self.assertFalse(bad.activate(KEY)["active"])
        self.assertFalse(self.http.requests)

    def test_activation_privacy_restart_and_unlink(self):
        self.assertFalse(self.access.allowed())
        info = self.access.activate(f"  {KEY.lower()}\n")
        self.assertTrue(info["active"])
        self.assertEqual(info["status"], "trialing")
        path, payload, auth = self.http.requests[0]
        self.assertIsNone(auth)
        self.assertEqual(path, "/api/v1/activate/")
        self.assertEqual(payload, dict(key=KEY, device_id=str(uuid.UUID(payload["device_id"])),
                                       name=subscription.device_name()))
        saved = self.path.read_text()
        for secret in (KEY, TOKEN, payload["device_id"]):
            self.assertNotIn(secret, json.dumps(info))
        self.assertNotIn(KEY, saved)
        if os.name == "posix":
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        elif sys.platform == "win32":
            self.assertNotIn(TOKEN, saved)
        other = subscription.Subscription("https://other.example", self.path)
        self.assertFalse(other.info()["linked"])
        again = subscription.Subscription(self.origin, self.path)
        self.assertFalse(again.allowed())
        self.http.answer = 200, grant()
        self.assertEqual(again.verify()["status"], "active")
        self.assertEqual(self.http.requests[1], ("/api/v1/verify/", {}, f"Bearer {TOKEN}"))
        self.http.answer = 200, {"ok": True}
        self.assertFalse(again.deactivate()["linked"])
        self.assertEqual(self.http.requests[2], ("/api/v1/deactivate/", {}, f"Bearer {TOKEN}"))
        self.assertNotIn(TOKEN, self.path.read_text())
        restart = subscription.Subscription(self.origin, self.path)
        self.assertEqual(restart.device_id, payload["device_id"])
        self.assertFalse(restart.verify()["active"])

    def test_never_forwards_arbitrary_secrets_or_follows_redirects(self):
        for key in ("session", "my-password", None, [], KEY + "xyz"):
            self.assertEqual(self.access.activate(key)["problem"], "invalid_key")
        self.assertFalse(self.http.requests)
        self.http.answer = 307, {}
        self.assertEqual(self.access.activate(KEY)["problem"], "unavailable")
        self.assertEqual(len(self.http.requests), 1)
        self.assertFalse(self.access.allowed())

    def test_only_valid_fresh_grants_are_accepted(self):
        for status, data, problem in (
                (200, grant(), "unavailable"),
                (200, dict(grant(), token="bad\r\n"), "unavailable"),
                (200, dict(grant("cancelled"), token=TOKEN), "unavailable"),
                (200, dict(grant(seconds=-2), token=TOKEN), "inactive"),
                (200, dict(grant(), token=TOKEN, expires_at="2050-01-01"), "unavailable"),
                (401, {"error": "invalid_key"}, "invalid_key"),
                (403, {"error": "inactive"}, "inactive"),
                (409, {"error": "device_limit"}, "device_limit"),
                (429, {"error": "rate_limited"}, "rate_limited"),
                (500, {"error": KEY}, "unavailable")):
            self.http.answer = status, data
            info = self.access.activate(KEY)
            self.assertEqual(info["problem"], problem)
            self.assertFalse(info["linked"] or info["active"])
            self.assertNotIn(KEY, json.dumps(info))
        self.assertEqual(len({p["device_id"] for _, p, _ in self.http.requests}), 1)

    def test_lost_connection_has_a_hard_limit_and_can_unlink_offline(self):
        self.access.activate(KEY)
        self.http.answer = 503, {}
        offline = self.access.verify()
        self.assertTrue(offline["active"])
        self.assertAlmostEqual(offline["offline_until"] / 1000, time.time() + 900, delta=2)
        with patch.object(subscription.time, "time", return_value=time.time() + 610):
            self.assertEqual(self.access.verify()["offline_until"], offline["offline_until"])
        self.assertFalse(subscription.Subscription(self.origin, self.path).allowed())
        with patch.object(subscription.time, "time", return_value=time.time() + 901):
            self.assertFalse(self.access.allowed())
        with patch.object(subscription.time, "monotonic", return_value=time.monotonic() + 901):
            self.assertFalse(self.access.allowed())
            self.assertEqual(self.access.verify()["status"], "unavailable")
        info = self.access.deactivate()
        self.assertFalse(info["linked"])
        self.assertEqual(info["problem"], "remove_online")
        self.assertFalse(subscription.Subscription(self.origin, self.path).info()["linked"])

    def test_expiry_cancellation_reactivation_and_remote_revocation(self):
        self.http.answer = 200, dict(grant(seconds=30), token=TOKEN)
        self.access.activate(KEY)
        self.http.answer = 503, {}
        self.assertAlmostEqual(self.access.verify()["offline_until"] / 1000, time.time() + 30, delta=2)
        with patch.object(subscription.time, "time", return_value=time.time() + 31):
            self.assertFalse(self.access.allowed())
        self.http.answer = 403, {"error": "inactive"}
        self.assertFalse(self.access.verify()["active"])
        self.http.answer = 200, grant()
        self.assertTrue(self.access.verify()["active"])
        self.http.answer = 401, {"error": "invalid_token"}
        self.assertFalse(self.access.verify()["linked"])
        self.assertFalse(subscription.Subscription(self.origin, self.path).info()["linked"])

    def test_idle_heartbeat_runs_without_a_page(self):
        self.access.activate(KEY)
        self.http.answer = 403, {"error": "inactive"}
        self.access.next_check = 0
        self.access.start()
        for _ in range(100):
            if not self.access.allowed():
                break
            time.sleep(.01)
        self.assertEqual(self.access.info()["status"], "inactive")

    def test_unwritable_storage_cannot_grant_access(self):
        with patch.object(self.access, "_save", side_effect=[None, OSError()]):
            self.assertEqual(self.access.activate(KEY)["problem"], "storage")
            self.assertFalse(self.access.allowed())

    def test_a_replaced_token_is_not_overwritten_by_an_older_process(self):
        self.access.activate(KEY)
        other = subscription.Subscription(self.origin, self.path)
        other._save("C" * 43)
        self.http.answer = 401, {"error": "invalid_token"}
        self.assertFalse(self.access.verify()["active"])
        self.assertEqual(subscription.Subscription(self.origin, self.path).token, "C" * 43)


@unittest.skipUnless(os.name == "posix", "The original dashboard runs on Linux, WSL and macOS.")
class DashboardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.access = subscription.Subscription("https://service.example", Path(tmp.name) / "device.json")
        self.fleet = server.Fleet([], access=self.access)
        self.addCleanup(self.fleet.pool.shutdown)
        self.addCleanup(self.fleet.scan_pool.shutdown)
        self.addCleanup(self.fleet.supervisor.close)

    def test_when_paused_no_controls_or_background_work_but_shutdown_remains(self):
        cid = "a" * 64
        worker = self.fleet.workers[cid] = Mock(demo=False)
        worker.call.return_value = {"ok": False}
        for op in ("signin", "launch", "check", "rejoin", "look", "frame", "watch", "send_key", "send_mouse",
                   "send_text", "tune", "raid"):
            result = self.fleet.handle(dict(op=op, id=cid, boss="boss"))
            self.assertFalse(result["license"]["active"])
        with patch.object(server, "docker", side_effect=AssertionError):
            self.fleet.supervisor.tick()
            self.fleet.raids.tick()
            self.fleet.watch({"ids": [cid]}, Mock(side_effect=AssertionError))
            with patch.object(self.fleet, "needs_check", return_value=True):
                self.fleet.passed(cid)
        self.assertFalse(worker.mock_calls)
        self.fleet.handle(dict(op="shutdown", id=cid))
        worker.call.assert_called_once_with({"op": "shutdown"})
        with patch.object(server.saved_accounts, "helper", return_value=True), patch.object(self.fleet.saved, "forget") as forget:
            self.fleet.handle({"op": "forget"})
            forget.assert_called_once()
        with patch.object(launch.subscription, "Subscription", return_value=self.access), self.assertRaises(SystemExit):
            launch.launch(None, None, "123")

    def test_only_local_activation_requests_may_reach_service(self):
        local = start(self, server.Handler)
        local.fleet = self.fleet
        for origin, token, expected in (("https://example.org", "1", 403), ("http://" + local.host, "", 403),
                                        ("http://" + local.host, "1", 200)):
            client = http.client.HTTPConnection(local.host, timeout=5)
            self.addCleanup(client.close)
            with patch.object(subscription, "post", return_value=dict(grant(), token=TOKEN)) as post:
                client.request("POST", "/api", json.dumps({"op": "license_activate", "key": KEY}),
                               {"Content-Type": "application/json", "X-Tonic": token, "Origin": origin})
                reply = client.getresponse()
                self.assertEqual(reply.status, expected)
                self.assertEqual(post.call_count, int(expected == 200))
                content = reply.read().decode()
                self.assertNotIn(KEY, content)
                self.assertNotIn(TOKEN, content)
        self.assertTrue(self.access.allowed())


if __name__ == "__main__":
    unittest.main()
