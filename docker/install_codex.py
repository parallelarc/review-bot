"""Extract the pinned official Codex runtime bundle from its platform npm archive."""

import base64
import hashlib
import platform
import posixpath
import shutil
import tarfile
import urllib.request
from pathlib import Path

VERSION = "0.167.0"
PLATFORMS = {
    "aarch64": (
        "arm64",
        "5cv+sybRWqpRJL6KCv3YSnIx1GHRmjek997C38n1Zfno4HomKDLkNSjWLDOOc2+ISlVNSRRnySWq4zKmzlY12g==",
    ),
    "x86_64": (
        "x64",
        "FNc7danfUng9Sp6w+Fh7kofNHHZpA6VMyNKWsWrS3OwHly69gywTWeiuwrUPXpJSho8Df4xqRsHfHRPzj7zYQg==",
    ),
}
DEST_ROOT = Path("/usr/local/lib/codex")
arch, checksum = PLATFORMS[platform.machine()]
url = f"https://registry.npmjs.org/@openai/codex/-/codex-{VERSION}-linux-{arch}.tgz"
cache = Path("/var/cache/review-cli") / f"codex-{VERSION}-linux-{arch}.tgz"
if not cache.is_file():
    with (
        urllib.request.urlopen(url, timeout=180) as response,
        cache.with_suffix(".part").open("wb") as out,
    ):
        shutil.copyfileobj(response, out)
    cache.with_suffix(".part").replace(cache)
with cache.open("rb") as archive:
    if hashlib.file_digest(archive, "sha512").digest() != base64.b64decode(checksum):
        cache.unlink()
        raise ValueError("Codex archive checksum mismatch")
    archive.seek(0)
    if DEST_ROOT.exists():
        shutil.rmtree(DEST_ROOT)
    DEST_ROOT.mkdir(parents=True, mode=0o755)
    with tarfile.open(fileobj=archive, mode="r|gz") as tar:
        for member in tar:
            if not member.isfile():
                continue
            norm = posixpath.normpath(member.name)
            parts = norm.split("/")
            # Expected layout: package/vendor/<target-triple>/<rel...>
            if (
                len(parts) < 4
                or parts[0] != "package"
                or parts[1] != "vendor"
                or any(p in ("", ".", "..") for p in parts)
            ):
                continue
            rel = posixpath.join(*parts[3:])
            # Skip desktop audio/GStreamer voice libraries unused in headless containers.
            if rel == "codex-resources/voice" or rel.startswith(
                "codex-resources/voice/"
            ):
                continue
            dest = (DEST_ROOT / rel).resolve()
            if not dest.is_relative_to(DEST_ROOT.resolve()):
                raise ValueError(f"Unsafe archive path: {member.name}")
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            with tar.extractfile(member) as src, dest.open("xb") as out:
                shutil.copyfileobj(src, out)
            is_exec = (
                bool(member.mode & 0o111)
                or rel.startswith(("bin/", "codex-path/"))
                or rel == "codex-resources/bwrap"
            )
            dest.chmod(0o755 if is_exec else 0o644)

for required in (
    "bin/codex",
    "bin/codex-code-mode-host",
    "codex-path/rg",
    "codex-resources/bwrap",
    "codex-package.json",
):
    if not (DEST_ROOT / required).is_file():
        raise ValueError(f"Missing Codex runtime file in package: {required}")
