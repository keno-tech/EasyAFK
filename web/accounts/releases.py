"""Verify staged Windows releases and require a pinned publisher in production."""
from functools import lru_cache
import hashlib
import json
import os
import re

from django.conf import settings


DOWNLOADS = {"windows": "EasyAFKSetup.exe", "source": "EasyAFK-Pro-Source.zip"}
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}")


@lru_cache(maxsize=8)
def _matches(path, size, modified_ns, changed_ns, inode, expected):
    # Release staging replaces files atomically. Production mounts this read-only.
    with path.open("rb") as file:
        return size > 0 and hashlib.file_digest(file, "sha256").hexdigest() == expected


def _publisher(manifest):
    # Evidence recorded by sign-pro.ps1 after Windows verification. Protect the
    # release directory and verify Windows trust independently before transfer.
    record = manifest.get("authenticode")
    expected = settings.CODE_SIGNING_THUMBPRINT
    return (
        isinstance(record, dict) and re.fullmatch("[0-9a-f]{40}", expected)
        and record.get("signer_thumbprint") == expected
        and re.fullmatch("[0-9a-f]{40}", record.get("timestamp_thumbprint", ""))
        and record.get("installer_sha256") == manifest["sha256"][DOWNLOADS["windows"]]
    )


def release_manifest():
    try:
        directory = settings.DOWNLOAD_DIR
        path = directory / "release.json"
        before = path.read_bytes()
        manifest = json.loads(before)
        if not isinstance(manifest, dict) or manifest["origin"] != settings.SITE_URL:
            return None
        if not settings.DEVELOPMENT and (not _publisher(manifest) or not VERSION.fullmatch(manifest["version"])):
            return None
        for filename in DOWNLOADS.values():
            package = directory / filename
            stat = package.stat()
            expected = manifest["sha256"][filename]
            if not re.fullmatch("[0-9a-f]{64}", expected) or not _matches(
                package, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino, expected
            ):
                return None
        return manifest if path.read_bytes() == before else None
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None


def release_ready():
    return release_manifest() is not None


def open_download(variant):
    """Verify the exact handle being streamed, even during a concurrent publish."""
    manifest = release_manifest()
    if not manifest or variant not in DOWNLOADS:
        return None
    name = DOWNLOADS[variant]
    file = None
    try:
        file = (settings.DOWNLOAD_DIR / name).open("rb")
        if os.fstat(file.fileno()).st_size and hashlib.file_digest(file, "sha256").hexdigest() == manifest["sha256"][name]:
            file.seek(0)
            return file
    except OSError:
        pass
    if file:
        file.close()
    return None
