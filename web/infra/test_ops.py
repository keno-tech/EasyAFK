"""Offline regressions. Run python3 -B infra/test_ops.py from web/."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ops


class Checks(unittest.TestCase):
    def test_public_probes(self):
        responses = [(200, "", b'{"ok":true}')]
        for variant in ("windows", "source"):
            responses.append((302, f"/login/?next=/download/{variant}/", b""))
        with patch.object(ops, "request", side_effect=responses):
            ops.public("app.example.test", True)

    def test_fail_closed(self):
        for response in ((302, "/", b'{"ok":true}'), (200, "", b"HTML"), (200, "", b'{"ok":1}')):
            with patch.object(ops, "request", return_value=response), self.assertRaises(ops.Failure):
                ops.public("app.example.test", False)
        with patch.object(ops, "request", return_value=(200, "", b'{"ok":true}')), self.assertRaises(ops.Failure):
            ops.public("app.example.test", True)

    def test_worker_and_edge(self):
        rows = "web running healthy\ndb running healthy\nworker running healthy\n"
        with patch.object(ops, "compose", return_value=rows):
            ops.containers({})
            with self.assertRaises(ops.Failure):
                ops.containers({"caddy": {}})
        for bad in (rows.replace("worker running healthy", "worker running unhealthy"),
                    rows + "worker running healthy\n"):
            with patch.object(ops, "compose", return_value=bad), self.assertRaises(ops.Failure):
                ops.containers({})

    def test_origin_and_stripe_mode(self):
        keys = [f"{i:02x}" * 24 + "0123456789abcdef" for i in range(4)]
        env = dict(EASYAFK_ENV="production", TRUST_PROXY="1", SITE_URL="https://app.example.test",
                   DJANGO_SECRET_KEY=keys[0], LICENSE_SECRET=keys[1], STRIPE_SECRET_KEY="sk_test_fixture",
                   STRIPE_WEBHOOK_SECRET="whsec_fixture", STRIPE_PRICE_USD="price_a",
                   CODE_SIGNING_THUMBPRINT="a" * 40)
        services = {"web": {"environment": env},
                    "db": {"environment": {"DB_PASSWORD": keys[2], "POSTGRES_PASSWORD": keys[3]}}}
        with tempfile.TemporaryDirectory() as directory, patch.object(ops, "WEB", Path(directory)), \
                patch.object(ops, "compose", side_effect=lambda *_: json.dumps({"services": services})):
            ops.configuration(True)
            env["CODE_SIGNING_THUMBPRINT"] = ""
            with self.assertRaises(ops.Failure):
                ops.configuration(True)
            env["CODE_SIGNING_THUMBPRINT"] = "a" * 40
            env["SITE_URL"] = "https://shop.example.co"
            with self.assertRaises(ops.Failure):
                ops.configuration(False)
            env["SITE_URL"] += "/unexpected"
            with self.assertRaises(ops.Failure):
                ops.configuration(True)

    def test_failure_hook(self):
        with patch("sys.argv", ["ops.py", "health", "--alert-hook", str(Path.cwd() / "unused")]), \
                patch.object(ops, "check", side_effect=ops.Failure("worker down")), \
                patch.object(ops.subprocess, "run") as run, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(ops.main(), 1)
            self.assertEqual(run.call_args.args[0][1:], ["health", "worker down"])


if __name__ == "__main__":
    unittest.main()
