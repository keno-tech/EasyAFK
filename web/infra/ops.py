"""Run on the Linux Compose host. Never log rendered configuration or provider errors."""
import argparse
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys

WEB = Path(__file__).resolve().parents[1]


class Failure(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Failure(message)


def compose(*args, script=None):
    try:
        return subprocess.run(
            ["docker", "compose", *args], cwd=WEB, input=script, capture_output=True,
            check=True, timeout=120 if script else 20,
        ).stdout.decode()
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise Failure(f"Compose {args[0]} failed. Check Docker, the selected project and configuration.") from None


def configuration(test):
    env_file = WEB / ".env"
    if env_file.exists():
        require(not env_file.stat().st_mode & 0o077, "Restrict web/.env to the owner (chmod 600).")
    services = json.loads(compose("config", "--format", "json"))["services"]
    web, db = services["web"], services["db"]
    app, database = web["environment"], db["environment"]
    require(app["EASYAFK_ENV"] == "production" and app["TRUST_PROXY"] == "1",
            "Production settings and TRUST_PROXY=1 required.")
    origin = app["SITE_URL"]
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    require(re.fullmatch(rf"https://(?:{label}\.)+[a-z]{{2,63}}", origin) and len(origin) <= 261,
            "SITE_URL must be a lowercase HTTPS DNS origin on port 443 with no path or trailing slash.")
    host = origin[8:]
    require(test or not re.search(r"(^|\.)(localhost|invalid|test|local|example|example\.(com|net|org))$", host),
            "Replace the example SITE_URL or select --test-mode for staging.")
    keys = [app["DJANGO_SECRET_KEY"], app["LICENSE_SECRET"],
            database["DB_PASSWORD"], database["POSTGRES_PASSWORD"]]
    require(len(set(keys)) == 4 and all(re.fullmatch("[0-9a-fA-F]{64}", k) and len(set(k)) >= 8 for k in keys),
            "Use four distinct random 32-byte hex secrets as described in DEPLOY.md.")
    mode = "test" if test else "live"
    require(re.fullmatch(rf"[sr]k_{mode}_[A-Za-z0-9]+", app["STRIPE_SECRET_KEY"]),
            f"Expected a Stripe {mode} server key.")
    require(re.fullmatch(r"whsec_[A-Za-z0-9]+", app["STRIPE_WEBHOOK_SECRET"]),
            "Check the Stripe webhook secret.")
    require(re.fullmatch("price_[A-Za-z0-9]+", app["STRIPE_PRICE_USD"]),
            "Set the Stripe price ID for the USD 9.99 monthly plan.")
    require(re.fullmatch("[A-Fa-f0-9]{40}", app.get("CODE_SIGNING_THUMBPRINT", "")),
            "Set CODE_SIGNING_THUMBPRINT to the Windows publisher certificate thumbprint.")
    require(not db.get("ports"), "PostgreSQL must stay private.")
    ports = web.get("ports", [])
    if "caddy" in services:
        require(not ports and services["caddy"]["environment"]["SITE_URL"] == origin,
                "Check the Caddy origin and remove web port mappings.")
    else:
        require(all(p.get("host_ip") == "127.0.0.1" for p in ports), "Bind web to loopback only.")
    return services, host


def containers(services):
    rows = compose("ps", "--format", "{{.Service}} {{.State}} {{.Health}}").splitlines()
    for service in ("db", "web", "worker", "caddy"):
        if service == "caddy" and service not in services:
            continue
        matches = [row.split() for row in rows if row.startswith(service + " ")]
        expected = [service, "running"]
        if service != "caddy":
            expected.append("healthy")
        require(matches == [expected], f"Expected one healthy running {service} container.")


def request(host, path):
    connection = http.client.HTTPSConnection(host, timeout=8)
    try:
        connection.request("GET", path, headers={"Cache-Control": "no-cache"})
        response = connection.getresponse()
        return response.status, response.getheader("Location", ""), response.read(1024)
    except (OSError, http.client.HTTPException):
        raise Failure(f"Public HTTPS request failed for {path}. Check DNS, TLS and proxy.") from None
    finally:
        connection.close()


def public(host, ready):
    status, _, body = request(host, "/health/")
    try:
        ok = json.loads(body).get("ok") is True
    except (ValueError, AttributeError):
        ok = False
    require(status == 200 and ok, "Public /health/ did not return HTTP 200 and ok=true.")
    if ready:
        for variant in ("windows", "source"):
            path = f"/download/{variant}/"
            status, location, _ = request(host, path)
            require(status == 302 and location == f"/login/?next={path}",
                    f"Expected a login redirect for anonymous access to {path}.")


def check(args):
    services, host = configuration(args.test_mode)
    if args.action != "preflight":
        containers(services)
    if args.action != "health":
        command = (["run", "--rm", "--no-deps", "-T"] if args.action == "preflight"
                   else ["exec", "-T"])
        probe = Path(__file__).with_name("app_check.py").read_bytes()
        result = compose(*command, "web", "python", "-", args.action, host,
                         "providers" if args.providers else "offline", script=probe).strip()
        require(result == "ok", {
            "release": "Check the read-only release manifest, origin, files and digests.",
            "django": "Django deployment, origin, permissions or email settings check failed.",
            "database": "Check PostgreSQL connectivity, migrations and collected static files.",
            "stripe": "Stripe price lookup or monthly plan validation failed.",
            "smtp": "SMTP STARTTLS authentication failed.",
        }.get(result, "Application check failed. Check the deployed web image."))
    if args.action != "preflight":
        public(host, args.action == "ready")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("preflight", "ready", "health"))
    parser.add_argument("--test-mode", action="store_true", help="Require Stripe test mode for staging.")
    parser.add_argument("--providers", action="store_true", help="Read Stripe prices and authenticate SMTP.")
    parser.add_argument("--alert-hook", type=Path, help="Absolute executable path invoked only on failure.")
    args = parser.parse_args()
    if args.providers and args.action == "health":
        parser.error("Use --providers with preflight or ready.")
    if args.alert_hook and not args.alert_hook.is_absolute():
        parser.error("Use an absolute path for --alert-hook.")
    try:
        check(args)
    except (Failure, KeyError, ValueError, TypeError, OSError) as exc:
        reason = str(exc) if isinstance(exc, Failure) else "Invalid or unreadable Compose configuration."
        print(f"EasyAFK {args.action} failed. {reason}", file=sys.stderr)
        if args.alert_hook:
            try:
                subprocess.run([args.alert_hook, args.action, reason], check=True,
                               timeout=10, capture_output=True)
            except (OSError, subprocess.SubprocessError):
                print("Alert hook failed.", file=sys.stderr)
        return 1
    print(f"EasyAFK {args.action} passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
